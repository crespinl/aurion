"""Client minimal pour AurionWeb ENSIIE (connexion CAS + planning).

AurionWeb est une application JSF/PrimeFaces : il n'y a pas d'API publique,
on rejoue donc les requêtes que ferait le navigateur. Les identifiants internes
des composants (form:j_idtXXX, numéros de menu...) varient selon les instances,
ils sont donc détectés dynamiquement dans le HTML plutôt que codés en dur.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from .models import PARIS, Event

CAS_LOGIN_URL = (
    "https://cas.ensiie.fr/login"
    "?service=https%3A%2F%2Faurionweb.ensiie.fr%2F%2Flogin%2Fcas"
)
AURION_BASE = "https://aurionweb.ensiie.fr/"
MAIN_MENU = urljoin(AURION_BASE, "faces/MainMenuPage.xhtml")

# Libellés de menu qui mènent au planning personnel (insensible à la casse).
PLANNING_LABELS = [r"mon planning", r"planning"]
# Rubriques du menu à déplier en priorité pour trouver ce lien.
SUBMENU_HINTS = [r"emploi du temps", r"planning", r"scolarit"]

MENUID_RE = re.compile(r"sidebar_menuid['\"]?\s*[,:]\s*(?:value\s*:\s*)?['\"]([\d_]+)['\"]")


class AurionError(RuntimeError):
    pass


class AurionClient:
    def __init__(self, username: str, password: str, debug_dir: str | Path | None = None):
        self.username = username
        self._password = password
        self.session = requests.Session()
        self.session.headers["User-Agent"] = (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
        )
        self.debug_dir = Path(debug_dir) if debug_dir else None
        if self.debug_dir:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
        self._main_menu_html: str = ""
        self._planning_html: str | None = None
        self._planning_url: str | None = None

    # ------------------------------------------------------------------ utils
    def _dump(self, name: str, content: str) -> None:
        """Sauvegarde une page pour le débogage (jamais le mot de passe)."""
        if not self.debug_dir:
            return
        safe = content.replace(self._password, "***") if self._password else content
        (self.debug_dir / name).write_text(safe, encoding="utf-8")

    @staticmethod
    def _soup(html: str) -> BeautifulSoup:
        # Réponse AJAX JSF : le HTML utile est dans des blocs CDATA, ignorés
        # par html.parser. On ne garde que leur contenu.
        if "<partial-response" in html[:200]:
            html = "".join(re.findall(r"<!\[CDATA\[(.*?)\]\]>", html, re.S))
        return BeautifulSoup(html, "html.parser")

    @staticmethod
    def _form_fields(soup: BeautifulSoup, form_id: str = "form") -> dict[str, str]:
        """Récupère tous les champs d'un formulaire JSF (hidden, text, select...)."""
        form = soup.find("form", id=form_id) or soup.find("form")
        if form is None:
            raise AurionError("Formulaire JSF introuvable dans la page.")
        fields: dict[str, str] = {}
        for inp in form.find_all("input"):
            name = inp.get("name")
            if not name or inp.get("type") in ("submit", "button", "image"):
                continue
            if inp.get("type") in ("checkbox", "radio") and not inp.has_attr("checked"):
                continue
            fields[name] = inp.get("value", "")
        for sel in form.find_all("select"):
            name = sel.get("name")
            if not name:
                continue
            opt = sel.find("option", selected=True) or sel.find("option")
            fields[name] = opt.get("value", "") if opt else ""
        return fields

    @staticmethod
    def _view_state(html_or_xml: str) -> str | None:
        m = re.search(r'name="javax\.faces\.ViewState"[^>]*value="([^"]+)"', html_or_xml)
        if m:
            return m.group(1)
        m = re.search(
            r'<update id="[^"]*javax\.faces\.ViewState[^"]*"><!\[CDATA\[(.*?)\]\]>',
            html_or_xml,
            re.S,
        )
        return m.group(1) if m else None

    def _ajax_post(self, url: str, data: dict[str, str]) -> str:
        r = self.session.post(
            url,
            data=data,
            headers={
                "Faces-Request": "partial/ajax",
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
            timeout=30,
        )
        r.raise_for_status()
        return r.text

    # ------------------------------------------------------------------ login
    def login(self) -> None:
        """Connexion via le CAS ENSIIE, puis ouverture de la session Aurion."""
        r = self.session.get(CAS_LOGIN_URL, timeout=30)
        r.raise_for_status()
        self._dump("01_cas_login.html", r.text)

        soup = self._soup(r.text)
        form = soup.find("form", id="fm1") or soup.find("form")
        if form is None:
            raise AurionError("Formulaire CAS introuvable (voir debug/01_cas_login.html).")

        # Comme un navigateur : on n'envoie pas les cases non cochées (sinon le
        # CAS répond « typeMismatch on rememberMe » sur la valeur vide).
        data = {
            inp.get("name"): inp.get("value", "")
            for inp in form.find_all("input")
            if inp.get("name")
            and not (inp.get("type") in ("checkbox", "radio") and not inp.has_attr("checked"))
        }
        data["username"] = self.username
        data["password"] = self._password
        data.setdefault("_eventId", "submit")
        action = urljoin(r.url, form.get("action") or r.url)

        r = self.session.post(action, data=data, timeout=30, allow_redirects=True)
        self._dump("02_after_cas.html", r.text)

        if "cas.ensiie.fr" in r.url:
            # Toujours sur le CAS : mauvais identifiants, double authentification,
            # ou page intermédiaire (avertissement, consentement...).
            msg = self._soup(r.text).select_one(".alert, .errors, #msg, .error, .banner")
            detail = msg.get_text(" ", strip=True) if msg else "raison inconnue"
            raise AurionError(f"Échec de la connexion CAS : {detail}")

        if "aurionweb.ensiie.fr" not in r.url:
            raise AurionError(f"Redirection inattendue après le CAS : {r.url}")

        # On s'assure d'être sur la page d'accueil Aurion.
        if "MainMenuPage" not in r.url:
            r = self.session.get(MAIN_MENU, timeout=30)
        self._dump("03_main_menu.html", r.text)
        self._main_menu_html = r.text

    # ------------------------------------------------------------- navigation
    def _find_menu_links(self, html: str) -> list[tuple[str, str]]:
        """Renvoie [(libellé, menuid)] pour tous les liens du menu latéral."""
        soup = self._soup(html)
        links = []
        for a in soup.find_all("a"):
            onclick = a.get("onclick") or ""
            m = MENUID_RE.search(onclick)
            if m:
                links.append((a.get_text(" ", strip=True), m.group(1)))
        return links

    def _find_submenus(self, html: str) -> list[tuple[str, str]]:
        """Renvoie [(libellé, "submenu_XXX")] pour les rubriques non encore chargées.

        Ces rubriques n'ont pas d'onclick : le JS d'Aurion lit la classe CSS
        `submenu_XXX` du <li> et appelle la remoteCommand `chargerSousMenu`.
        """
        soup = self._soup(html)
        found = []
        for li in soup.find_all("li"):
            cls = next((c for c in li.get("class") or [] if c.startswith("submenu_")), None)
            a = li.find("a", recursive=False)
            if cls and a is not None:
                found.append((a.get_text(" ", strip=True), cls))
        return found

    def _remote_command_id(self, html: str) -> str:
        """Id du composant p:remoteCommand qui charge les sous-menus (form:j_idtXX)."""
        m = re.search(r'chargerSousMenu\s*=\s*function\(\)\s*\{\s*PrimeFaces\.ab\(\{\s*s:"([^"]+)"', html)
        if not m:
            raise AurionError("Fonction chargerSousMenu introuvable (voir debug/03_main_menu.html).")
        return m.group(1)

    def _update_view_state(self, xml: str) -> None:
        vs = self._view_state(xml)
        if vs:
            self._main_menu_html = re.sub(
                r'(name="javax\.faces\.ViewState"[^>]*value=")[^"]+',
                lambda m: m.group(1) + vs,
                self._main_menu_html,
            )

    def _expand_submenu(self, submenu: str) -> str:
        """Charge un sous-menu (remoteCommand PrimeFaces) et renvoie le fragment XML."""
        html = self._main_menu_html
        rc = self._remote_command_id(html)
        data = self._form_fields(self._soup(html))
        data.update(
            {
                "javax.faces.partial.ajax": "true",
                "javax.faces.source": rc,
                "javax.faces.partial.execute": rc,
                "javax.faces.partial.render": "form:sidebar",
                rc: rc,
                "webscolaapp.Sidebar.ID_SUBMENU": submenu,
            }
        )
        xml = self._ajax_post(MAIN_MENU, data)
        self._update_view_state(xml)
        return xml

    def open_planning(self) -> None:
        """Navigue du menu principal jusqu'à la page « Mon planning »."""
        html = self._main_menu_html

        def best(links: list[tuple[str, str]]) -> str | None:
            """Premier lien correspondant, par ordre de priorité de PLANNING_LABELS."""
            for p in PLANNING_LABELS:
                for lbl, mid in links:
                    if re.search(p, lbl, re.I):
                        return mid
            return None

        def promising(label: str) -> bool:
            return any(re.search(p, label, re.I) for p in SUBMENU_HINTS)

        links = self._find_menu_links(html)
        target = best(links)
        seen_labels = [lbl for lbl, _ in links]

        # Le lien est généralement dans une rubrique (« Emploi du temps ») chargée
        # à la demande : on déplie les rubriques, les plus prometteuses d'abord,
        # en largeur et sans jamais cliquer sur un lien final.
        queue = sorted(self._find_submenus(html), key=lambda s: not promising(s[0]))
        expanded: set[str] = set()
        while target is None and queue:
            lbl, sub = queue.pop(0)
            if sub in expanded or len(expanded) >= 15:
                continue
            expanded.add(sub)
            fragment = self._expand_submenu(sub)
            self._dump(f"04_{sub}.xml", fragment)
            sub_links = self._find_menu_links(fragment)
            seen_labels += [f"{lbl} > {l}" for l, _ in sub_links]
            target = best(sub_links)
            queue += [s for s in self._find_submenus(fragment) if s[1] not in expanded]

        if target is None:
            raise AurionError(
                "Lien vers le planning introuvable. Menus vus : "
                + (", ".join(seen_labels) or "aucun")
            )

        data = self._form_fields(self._soup(self._main_menu_html))
        data.update({"form:sidebar": "form:sidebar", "form:sidebar_menuid": target})
        r = self.session.post(MAIN_MENU, data=data, timeout=30, allow_redirects=True)
        r.raise_for_status()
        self._dump("05_planning.html", r.text)

        # Les ressources schedule.js sont chargées sur toutes les pages : on
        # cherche le widget lui-même.
        if 'PrimeFaces.cw("Schedule"' not in r.text:
            raise AurionError(
                f"La page atteinte ({r.url}) ne contient pas de composant planning."
            )
        self._planning_html = r.text
        self._planning_url = r.url

    # --------------------------------------------------------------- planning
    def _schedule_id(self) -> str:
        soup = self._soup(self._planning_html or "")
        div = soup.find(
            "div", class_=lambda c: c and ("schedule" in c.split() or "fc" in c.split())
        )
        if div is None or not div.get("id"):
            # Repli : chercher l'initialisation JS du widget Schedule.
            m = re.search(r'PrimeFaces\.cw\("Schedule",\s*"[^"]*",\s*\{\s*id\s*:\s*"([^"]+)"',
                          self._planning_html or "")
            if m:
                return m.group(1)
            raise AurionError("Composant planning introuvable (voir debug/05_planning.html).")
        return div["id"]

    def get_events(self, start: datetime, end: datetime) -> list[Event]:
        """Récupère les cours entre `start` et `end` (datetimes avec fuseau)."""
        if self._planning_html is None:
            self.open_planning()

        sid = self._schedule_id()
        soup = self._soup(self._planning_html)
        data = self._form_fields(soup)
        data.update(
            {
                "javax.faces.partial.ajax": "true",
                "javax.faces.source": sid,
                "javax.faces.partial.execute": sid,
                "javax.faces.partial.render": sid,
                sid: sid,
                f"{sid}_start": str(int(start.timestamp() * 1000)),
                f"{sid}_end": str(int(end.timestamp() * 1000)),
            }
        )
        # Champs normalement remplis par le JS de la page ; vides, le serveur
        # répond 500. Offset au sens de moment().zone() * 60000 (négatif à l'est).
        offset = start.astimezone(PARIS).utcoffset()
        if not data.get("form:offsetFuseauNavigateur"):
            data["form:offsetFuseauNavigateur"] = str(int(-offset.total_seconds() * 1000))
        if not data.get("form:largeurDivCenter"):
            data["form:largeurDivCenter"] = "1200"
        xml = self._ajax_post(self._planning_url, data)
        self._dump(f"06_events_{start:%Y%m%d}.xml", xml)

        # Le ViewState peut être renouvelé : on le garde pour les appels suivants.
        vs = self._view_state(xml)
        if vs:
            self._planning_html = re.sub(
                r'(name="javax\.faces\.ViewState"[^>]*value=")[^"]+',
                lambda m: m.group(1) + vs,
                self._planning_html,
            )

        m = re.search(
            rf'<update id="{re.escape(sid)}"><!\[CDATA\[(.*?)\]\]></update>', xml, re.S
        )
        if not m:
            raise AurionError("Réponse du planning inattendue (voir le dossier debug).")
        payload = json.loads(m.group(1))
        return [Event.from_aurion(e) for e in payload.get("events", [])]
