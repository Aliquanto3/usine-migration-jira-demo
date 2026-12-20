"""Capture du GIF du README (`docs/media/demo-agent.gif`) : la démo en Mode repli, dans Edge.

Démarre `usine ui` en Mode repli (sous-processus, 127.0.0.1, port libre), comme
`outils/controle_repetition.py` dont il reprend les fonctions de serveur et de recherche d'Edge,
puis pilote Edge sans fenêtre par le protocole DevTools (CDP) :

1. carte météo (`/`), puis défilement progressif jusqu'au tableau des Entités ;
2. Agent (`/agent`) : clic sur la question enregistrée « Pourquoi ENT-B est-elle rouge ? »,
   défilement jusqu'à la réponse contrôlée (« Contrôle : conforme », outils appelés) ;
3. clic sur la question du budget : refus « Hors périmètre ».

Chaque étape donne des images (capture de la page à 1280 × 800, réduite à 960 px de large),
assemblées en un GIF en boucle avec une palette commune. Durée d'environ 20 s.

Le client WebSocket du CDP est écrit ici avec la bibliothèque standard (une connexion locale,
trames texte), pour ne pas ajouter de dépendance. Pillow vient de `python-pptx`.

Usage, depuis la racine du dépôt : `uv run python -m outils.capturer_gif [--racine .]
[--sortie docs/media/demo-agent.gif] [--theme sombre|clair] [--port N] [--msedge CHEMIN]`.
Code de sortie : 0 GIF écrit, 2 capture impossible (Edge introuvable, serveur muet, élément de
page absent).
"""

import argparse
import base64
import io
import json
import os
import queue
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from outils.controle_repetition import (
    HOTE,
    ControleImpossible,
    arreter_serveur,
    attendre_serveur,
    demarrer_serveur,
    fin_journal,
    port_libre,
    trouver_msedge,
)

LARGEUR, HAUTEUR = 1280, 800
"""Taille de la page capturée, en pixels CSS."""
LARGEUR_GIF = 960
"""Largeur des images du GIF (réduction de la capture)."""
COULEURS = 160
"""Taille de la palette commune du GIF."""
DELAI_CDP_S = 30.0
"""Attente maximale d'Edge (port DevTools) et d'une réponse du CDP."""
DELAI_CAPTURE_S = 5.0
"""Attente d'une capture avant de forcer un rendu et de réessayer."""
TENTATIVES_CAPTURE = 3
SORTIE_DEFAUT = Path("docs/media/demo-agent.gif")
QUESTION_ROUGE = "Pourquoi ENT-B"
QUESTION_HORS_PERIMETRE = "budget"
THEMES = {"sombre": "dark", "clair": "light"}


Images = list[tuple[Image.Image, int]]
"""Images du GIF, chacune avec sa durée d'affichage en millisecondes."""


class DelaiDepasse(ControleImpossible):
    """Edge n'a pas répondu à temps à une commande CDP."""


# --- WebSocket minimal (RFC 6455, client) --------------------------------------------------


def encoder_trame(texte: str, masque: bytes) -> bytes:
    """Trame texte finale, masquée comme l'exige un client (masque de 4 octets)."""
    donnees = texte.encode("utf-8")
    longueur = len(donnees)
    entete = bytearray([0x81])
    if longueur < 126:
        entete.append(0x80 | longueur)
    elif longueur < 1 << 16:
        entete.append(0x80 | 126)
        entete += struct.pack("!H", longueur)
    else:
        entete.append(0x80 | 127)
        entete += struct.pack("!Q", longueur)
    masquees = bytes(octet ^ masque[i % 4] for i, octet in enumerate(donnees))
    return bytes(entete) + masque + masquees


def lire_trame(lire: Callable[[int], bytes]) -> tuple[int, bool, bytes]:
    """(code d'opération, trame finale, données) d'une trame lue par `lire(n)`."""
    premier, second = lire(2)
    longueur = second & 0x7F
    if longueur == 126:
        (longueur,) = struct.unpack("!H", lire(2))
    elif longueur == 127:
        (longueur,) = struct.unpack("!Q", lire(8))
    masque = lire(4) if second & 0x80 else b""
    donnees = lire(longueur) if longueur else b""
    if masque:
        donnees = bytes(octet ^ masque[i % 4] for i, octet in enumerate(donnees))
    return premier & 0x0F, bool(premier & 0x80), donnees


class ClientWebSocket:
    """Connexion WebSocket texte vers le CDP d'Edge (ws://127.0.0.1:port/...)."""

    def __init__(self, url: str) -> None:
        morceaux = urllib.parse.urlsplit(url)
        hote, port = morceaux.hostname or HOTE, morceaux.port or 80
        self._prise = socket.create_connection((hote, port), timeout=DELAI_CDP_S)
        cle = base64.b64encode(os.urandom(16)).decode("ascii")
        requete = (
            f"GET {morceaux.path} HTTP/1.1\r\nHost: {hote}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {cle}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self._prise.sendall(requete.encode("ascii"))
        reponse = b""
        while b"\r\n\r\n" not in reponse:
            morceau = self._prise.recv(1024)
            if not morceau:
                raise ControleImpossible("Edge a fermé la connexion DevTools")
            reponse += morceau
        if b" 101 " not in reponse.split(b"\r\n", 1)[0]:
            raise ControleImpossible("Edge a refusé la connexion DevTools")
        self._tampon = bytearray(reponse.split(b"\r\n\r\n", 1)[1])
        # Lecture continue dans un fil : Edge sans fenêtre peut cesser de répondre à une
        # capture si ses messages précédents (événements) attendent d'être lus.
        self._prise.settimeout(None)
        self._messages: queue.Queue[str | Exception] = queue.Queue()
        threading.Thread(target=self._lire_en_continu, daemon=True).start()

    def _lire(self, n: int) -> bytes:
        while len(self._tampon) < n:
            morceau = self._prise.recv(1 << 20)
            if not morceau:
                raise ControleImpossible("Edge a fermé la connexion DevTools")
            self._tampon += morceau
        donnees = bytes(self._tampon[:n])
        del self._tampon[:n]
        return donnees

    def _lire_en_continu(self) -> None:
        morceaux: list[bytes] = []
        try:
            while True:
                code, finale, donnees = lire_trame(self._lire)
                if code == 0x8:
                    raise ControleImpossible("Edge a fermé la connexion DevTools")
                if code in (0x1, 0x0):
                    morceaux.append(donnees)
                    if finale:
                        self._messages.put(b"".join(morceaux).decode("utf-8"))
                        morceaux = []
        except (OSError, ControleImpossible) as exc:
            self._messages.put(exc)

    def envoyer(self, texte: str) -> None:
        self._prise.sendall(encoder_trame(texte, os.urandom(4)))

    def recevoir(self, delai: float = DELAI_CDP_S) -> str:
        """Message texte suivant (trames de continuation recollées, ping ignoré)."""
        try:
            message = self._messages.get(timeout=max(0.0, delai))
        except queue.Empty as exc:
            raise DelaiDepasse(f"Edge ne répond plus après {delai:.0f} s") from exc
        if isinstance(message, Exception):
            raise ControleImpossible(f"connexion DevTools perdue : {message}") from message
        return message

    def fermer(self) -> None:
        self._prise.close()


# --- Page pilotée par le CDP ---------------------------------------------------------------


class Canal(Protocol):
    """Ce que `Page` attend de la connexion (`ClientWebSocket`, ou une doublure en test)."""

    def envoyer(self, texte: str) -> None: ...

    def recevoir(self, delai: float = DELAI_CDP_S) -> str: ...


class Page:
    """Un onglet d'Edge : commandes CDP, JavaScript, captures réduites."""

    def __init__(self, client: Canal) -> None:
        self._client = client
        self._numero = 0

    def commande(
        self, methode: str, *, delai: float = DELAI_CDP_S, **parametres: Any
    ) -> dict[str, Any]:
        """Envoie une commande CDP et attend sa réponse (les événements reçus sont ignorés).

        Une réponse arrivée après `DelaiDepasse` porte un ancien numéro : elle est ignorée.
        """
        self._numero += 1
        numero = self._numero
        self._client.envoyer(json.dumps({"id": numero, "method": methode, "params": parametres}))
        limite = time.monotonic() + delai
        while True:
            message = json.loads(self._client.recevoir(limite - time.monotonic()))
            if isinstance(message, dict) and message.get("id") == numero:
                if "error" in message:
                    raise ControleImpossible(f"CDP {methode} : {message['error']}")
                resultat = message.get("result", {})
                return resultat if isinstance(resultat, dict) else {}

    def js(self, expression: str) -> Any:
        resultat = self.commande(
            "Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True
        )
        return resultat.get("result", {}).get("value")

    def nombre(self, expression: str) -> float:
        valeur = self.js(expression)
        return float(valeur) if isinstance(valeur, int | float) else 0.0

    def _png(self) -> str:
        """PNG de la page en base64, avec relance (voir `capture`)."""
        for _ in range(TENTATIVES_CAPTURE - 1):
            try:
                return str(
                    self.commande("Page.captureScreenshot", delai=DELAI_CAPTURE_S, format="png")[
                        "data"
                    ]
                )
            except DelaiDepasse:
                self.js(
                    "new Promise(r => requestAnimationFrame(() => requestAnimationFrame("
                    "() => r(true))))"
                )
        return str(
            self.commande("Page.captureScreenshot", delai=DELAI_CAPTURE_S, format="png")["data"]
        )

    def capture(self) -> Image.Image:
        """Capture de la page, réduite à `LARGEUR_GIF`.

        Edge sans fenêtre laisse parfois une capture sans réponse : après `DELAI_CAPTURE_S`,
        on force un rendu de la page et on réessaie, `TENTATIVES_CAPTURE` fois au plus.
        """
        image = Image.open(io.BytesIO(base64.b64decode(self._png()))).convert("RGB")
        hauteur = round(image.height * LARGEUR_GIF / image.width)
        return image.resize((LARGEUR_GIF, hauteur), Image.Resampling.LANCZOS)

    def aller(self, url: str) -> None:
        self.commande("Page.navigate", url=url)
        limite = time.monotonic() + DELAI_CDP_S
        while time.monotonic() < limite and self.js("document.readyState") != "complete":
            time.sleep(0.1)
        self.js("document.fonts.ready.then(() => true)")
        time.sleep(0.6)  # laisse le script de la page appeler l'API et afficher ses blocs

    def cliquer_question(self, texte: str) -> None:
        trouve = self.js(
            "(() => { const b = [...document.querySelectorAll('button')]"
            f".find(x => x.textContent.includes({json.dumps(texte)}));"
            " if (!b) return false; b.click(); return true; })()"
        )
        if trouve is not True:
            raise ControleImpossible(f"question enregistrée introuvable : {texte!r}")
        time.sleep(1.0)

    def haut_element_actif(self) -> float:
        """Position de défilement qui montre l'élément focalisé (la réponse de l'Agent)."""
        return self.nombre(
            "(() => { const e = document.activeElement;"
            " if (!e || e === document.body) return 400;"
            " return Math.max(0, e.getBoundingClientRect().top + scrollY - 90); })()"
        )


def positions_lissees(depart: float, cible: float, pas: int) -> list[float]:
    """Positions intermédiaires d'un défilement, accéléré puis ralenti (`pas` positions)."""
    positions = []
    for i in range(1, pas + 1):
        t = i / pas
        positions.append(depart + (cible - depart) * t * t * (3 - 2 * t))
    return positions


def defiler(page: Page, images: Images, cible: float, pas: int = 10, duree: int = 70) -> None:
    depart = page.nombre("window.scrollY")
    for position in positions_lissees(depart, cible, pas):
        page.js(f"window.scrollTo(0, {position})")
        time.sleep(0.05)
        images.append((page.capture(), duree))


def scenario(page: Page, base: str) -> Images:
    """Les images du GIF : carte météo, réponse de l'Agent, refus hors périmètre."""
    images: Images = []
    page.aller(base + "/")
    images.append((page.capture(), 3000))
    bas = page.nombre("Math.min(document.documentElement.scrollHeight - innerHeight, 900)")
    defiler(page, images, bas, pas=14)
    images.append((page.capture(), 2500))

    page.aller(base + "/agent")
    images.append((page.capture(), 1800))
    page.cliquer_question(QUESTION_ROUGE)
    haut = page.haut_element_actif()
    page.js("window.scrollTo(0, 0)")
    images.append((page.capture(), 900))
    defiler(page, images, haut, pas=12)
    images.append((page.capture(), 3500))
    fin = page.nombre("document.documentElement.scrollHeight - innerHeight")
    if fin > haut + 40:
        defiler(page, images, fin, pas=10)
        images.append((page.capture(), 3000))

    defiler(page, images, 0, pas=8, duree=50)
    page.cliquer_question(QUESTION_HORS_PERIMETRE)
    haut = page.haut_element_actif()
    page.js("window.scrollTo(0, 0)")
    images.append((page.capture(), 700))
    defiler(page, images, haut, pas=12)
    images.append((page.capture(), 4000))
    return images


def assembler_gif(images: Images, sortie: Path) -> None:
    """GIF en boucle, palette commune tirée d'un échantillon des images."""
    if not images:
        raise ControleImpossible("aucune image capturée")
    echantillon = [image for image, _ in images[:: max(1, len(images) // 8)]]
    largeur, hauteur = echantillon[0].size
    montage = Image.new("RGB", (largeur, hauteur * len(echantillon)))
    for i, image in enumerate(echantillon):
        montage.paste(image.crop((0, 0, largeur, hauteur)), (0, i * hauteur))
    palette = montage.quantize(colors=COULEURS, method=Image.Quantize.MEDIANCUT)
    cadres = [image.quantize(palette=palette, dither=Image.Dither.NONE) for image, _ in images]
    sortie.parent.mkdir(parents=True, exist_ok=True)
    cadres[0].save(
        sortie,
        save_all=True,
        append_images=cadres[1:],
        duration=[duree for _, duree in images],
        loop=0,
        optimize=True,
        disposal=1,
    )


def url_devtools(port: int) -> str:
    """URL WebSocket du premier onglet d'Edge, dès que le port DevTools répond."""
    limite = time.monotonic() + DELAI_CDP_S
    while time.monotonic() < limite:
        try:
            with urllib.request.urlopen(f"http://{HOTE}:{port}/json", timeout=5) as reponse:
                cibles = json.loads(reponse.read())
            for cible in cibles:
                if cible.get("type") == "page":
                    return str(cible["webSocketDebuggerUrl"])
        except (OSError, ValueError):
            pass
        time.sleep(0.2)
    raise ControleImpossible(f"Edge n'ouvre pas son port DevTools après {DELAI_CDP_S:.0f} s")


def capturer(base: str, msedge: str, theme: str, sortie: Path) -> tuple[int, float]:
    """Pilote Edge sur `base`, écrit le GIF ; rend (nombre d'images, durée en secondes)."""
    port = port_libre()
    with tempfile.TemporaryDirectory(prefix="capture-gif-", ignore_cleanup_errors=True) as profil:
        edge = subprocess.Popen(
            [
                msedge,
                "--headless=new",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={profil}",
                f"--window-size={LARGEUR},{HAUTEUR}",
                "--hide-scrollbars",
                # Sans ces options, Edge sans fenêtre peut cesser de produire des images pour
                # un onglet jugé en arrière-plan : `Page.captureScreenshot` ne répond plus.
                "--disable-renderer-backgrounding",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--no-first-run",
                "--no-default-browser-check",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            client = ClientWebSocket(url_devtools(port))
            try:
                page = Page(client)
                page.commande("Page.enable")
                page.commande("Page.bringToFront")
                page.commande(
                    "Emulation.setDeviceMetricsOverride",
                    width=LARGEUR,
                    height=HAUTEUR,
                    deviceScaleFactor=1,
                    mobile=False,
                )
                page.commande(
                    "Emulation.setEmulatedMedia",
                    features=[{"name": "prefers-color-scheme", "value": THEMES[theme]}],
                )
                images = scenario(page, base)
            finally:
                client.fermer()
        finally:
            edge.terminate()
            try:
                edge.wait(timeout=10)
            except subprocess.TimeoutExpired:
                edge.kill()
    assembler_gif(images, sortie)
    return len(images), sum(duree for _, duree in images) / 1000


def main(arguments: Sequence[str] | None = None) -> int:
    analyseur = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else "")
    analyseur.add_argument("--racine", type=Path, default=Path("."))
    analyseur.add_argument("--sortie", type=Path, default=SORTIE_DEFAUT)
    analyseur.add_argument("--theme", choices=sorted(THEMES), default="sombre")
    analyseur.add_argument("--port", type=int, default=None)
    analyseur.add_argument("--msedge", default=None)
    options = analyseur.parse_args(arguments)
    racine = options.racine.resolve()
    sortie = options.sortie if options.sortie.is_absolute() else racine / options.sortie
    port = options.port or port_libre()
    base = f"http://{HOTE}:{port}"
    with tempfile.TemporaryFile() as journal:
        try:
            msedge = trouver_msedge(options.msedge)
            serveur = demarrer_serveur(racine, port, journal)
            try:
                attendre_serveur(base, serveur)
                nombre, duree = capturer(base, msedge, options.theme, sortie)
            finally:
                arreter_serveur(serveur)
        except ControleImpossible as exc:
            print(f"Capture impossible : {exc}{fin_journal(journal)}", file=sys.stderr)
            return 2
    taille = sortie.stat().st_size / 1e6
    print(f"GIF écrit : {sortie} ({nombre} images, {duree:.1f} s, {taille:.2f} Mo)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
