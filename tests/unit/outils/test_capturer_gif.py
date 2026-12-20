"""Outil `outils/capturer_gif.py` : trames WebSocket, défilement, assemblage, sans Edge."""

import base64
import io
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image, ImageSequence

from outils.capturer_gif import (
    DelaiDepasse,
    Page,
    assembler_gif,
    encoder_trame,
    lire_trame,
    main,
    positions_lissees,
)
from outils.controle_repetition import ControleImpossible


def _lecteur(donnees: bytes) -> Callable[[int], bytes]:
    reste = bytearray(donnees)

    def lire(n: int) -> bytes:
        morceau = bytes(reste[:n])
        del reste[:n]
        return morceau

    return lire


@pytest.mark.parametrize("taille", [0, 5, 125, 126, 300, 70_000])
def test_trame_masquee_relue_a_l_identique(taille: int) -> None:
    texte = "é" * (taille // 2) + "a" * (taille % 2)
    trame = encoder_trame(texte, b"\x01\x02\x03\x04")
    assert trame[0] == 0x81
    assert trame[1] & 0x80  # un client masque toujours
    code, finale, donnees = lire_trame(_lecteur(trame))
    assert (code, finale, donnees.decode("utf-8")) == (1, True, texte)


def test_trame_serveur_non_masquee() -> None:
    corps = b'{"id": 1}'
    code, finale, donnees = lire_trame(_lecteur(bytes([0x81, len(corps)]) + corps))
    assert (code, finale, donnees) == (1, True, corps)


def test_defilement_lisse_finit_sur_la_cible() -> None:
    positions = positions_lissees(100, 500, 10)
    assert len(positions) == 10
    assert positions[-1] == pytest.approx(500)
    assert positions == sorted(positions)


def test_gif_assemble_avec_ses_durees(tmp_path: Path) -> None:
    images = [
        (Image.new("RGB", (40, 30), couleur), duree)
        for couleur, duree in [("red", 300), ("blue", 500), ("green", 700)]
    ]
    sortie = tmp_path / "media" / "demo.gif"
    assembler_gif(images, sortie)
    with Image.open(sortie) as gif:
        durees = [cadre.info["duration"] for cadre in ImageSequence.Iterator(gif)]
    assert durees == [300, 500, 700]


def test_gif_sans_image_refuse(tmp_path: Path) -> None:
    with pytest.raises(ControleImpossible):
        assembler_gif([], tmp_path / "vide.gif")


def test_edge_introuvable_code_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--racine", str(tmp_path), "--msedge", str(tmp_path / "absent.exe")])
    assert code == 2
    assert "Edge introuvable" in capsys.readouterr().err
    assert not (tmp_path / "docs").exists()


class _CanalCapricieux:
    """Doublure du CDP : la première capture reste sans réponse, la seconde aboutit."""

    def __init__(self, png: str) -> None:
        self._png = png
        self._attente: list[str] = []
        self.methodes: list[str] = []

    def envoyer(self, texte: str) -> None:
        commande = json.loads(texte)
        self.methodes.append(commande["method"])
        numero = commande["id"]
        if commande["method"] == "Runtime.evaluate":
            self._attente.append(json.dumps({"id": numero, "result": {"result": {"value": 1}}}))
        elif self.methodes.count("Page.captureScreenshot") > 1:
            ancienne = json.dumps({"id": numero - 2, "result": {"data": "périmée"}})
            evenement = json.dumps({"method": "Page.frameNavigated", "params": {}})
            reponse = json.dumps({"id": numero, "result": {"data": self._png}})
            self._attente += [ancienne, evenement, reponse]

    def recevoir(self, delai: float = 0.0) -> str:
        if not self._attente:
            raise DelaiDepasse("muet")
        return self._attente.pop(0)


def test_capture_relancee_apres_un_silence() -> None:
    tampon = io.BytesIO()
    Image.new("RGB", (1280, 800), "navy").save(tampon, format="PNG")
    canal = _CanalCapricieux(base64.b64encode(tampon.getvalue()).decode("ascii"))
    image = Page(canal).capture()
    assert canal.methodes == [
        "Page.captureScreenshot",
        "Runtime.evaluate",
        "Page.captureScreenshot",
    ]
    assert image.size == (960, 600)


class _CanalSansCapture(_CanalCapricieux):
    """Doublure du CDP : aucune capture n'aboutit, le JavaScript répond."""

    def envoyer(self, texte: str) -> None:
        commande = json.loads(texte)
        self.methodes.append(commande["method"])
        if commande["method"] == "Runtime.evaluate":
            reponse = {"id": commande["id"], "result": {"result": {"value": 1}}}
            self._attente.append(json.dumps(reponse))


def test_capture_abandonnee_apres_trois_silences() -> None:
    canal = _CanalSansCapture("")
    with pytest.raises(DelaiDepasse):
        Page(canal).capture()
    assert canal.methodes.count("Page.captureScreenshot") == 3
