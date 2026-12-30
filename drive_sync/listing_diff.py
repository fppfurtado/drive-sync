"""Classificação de divergência Path1↔Path2 a partir dos listings do rclone (#94).

Responde à pergunta que governa a decisão de recovery de um abort rc=7:
**o `--resync` só enviaria arquivos do disco, ou traria algo de volta do remoto
ou sobrescreveria conteúdo divergente?**

Por que os listings e não o texto do log (evidência empírica, rclone v1.74.3):

- `--resync` **nunca deleta** — um arquivo removido de um lado é RESTAURADO a
  partir do outro. Gatear por "0 deleções" num resync é sempre-verdadeiro.
- Um arquivo divergente nos dois lados é SOBRESCRITO (o perdedor é destruído), e
  no log isso sai como `Skipped copy as --dry-run is set` — **a mesma assinatura**
  de uma adição pura inofensiva.

Ou seja: a superfície de texto do dry-run **não carrega** a distinção
segura/destrutiva. Os listings carregam: um path só no Path1 seria enviado; só no
Path2, trazido ao disco; presente nos dois com metadata divergente é overwrite.

Formato do `.lst` (bisync listing v1):

    # bisync listing v1 from 2026-09-21T11:35:39.728281922+0000
    -   981416 - - 2026-08-26T14:19:31.000000000+0000 "2ºVia IPTU.pdf"
    d       -1 - - 2026-08-16T18:15:33.000000000+0000 "caldav"

Campos: tipo (`-` arquivo, `d` diretório) · size · hash · id · mtime · path
entre aspas. Os campos de hash/id vêm **vazios (`-`) nos dois lados**, inclusive
no protondrive — a comparação é por size + mtime, o mesmo critério que o bisync
já usa por default (sem `--checksum`).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# `<tipo> <size> <hash> <id> <mtime> "<path>"` — path entre aspas (pode conter espaços).
_ENTRY_RE = re.compile(
    r'^(?P<kind>[-d])\s+(?P<size>-?\d+)\s+\S+\s+\S+\s+(?P<mtime>\S+)\s+"(?P<path>.*)"\s*$'
)
_HEADER_PREFIX = "# bisync listing"

# Tolerância default de mtime. O protondrive trunca para segundos
# (`...31.000000000`) enquanto o FS local guarda nanossegundos
# (`...31.188035120`) — comparar mtime cru acusaria divergência em TODO arquivo.
# Espelha o `--modify-window` do rclone, para quem 1s exato já é diferença.
DEFAULT_MODIFY_WINDOW_SECONDS = 1.0


class ListingParseError(Exception):
    """Listing ausente, ilegível ou de formato não reconhecido (fail-safe)."""


@dataclass(frozen=True)
class Entry:
    kind: str       # "-" arquivo, "d" diretório
    size: int
    mtime: float    # epoch seconds
    path: str

    @property
    def is_dir(self) -> bool:
        return self.kind == "d"


@dataclass
class Divergence:
    """Veredito da comparação de dois listings."""

    only_path1: list[str] = field(default_factory=list)
    only_path2: list[str] = field(default_factory=list)
    overwrites: list[str] = field(default_factory=list)
    identical: int = 0

    @property
    def upload_only(self) -> bool:
        """True se o resync no máximo ENVIA itens que só existem no Path1 (local).

        É o critério do gate de ADR-019 e do diagnóstico manual; o gate ainda aceita
        o remoto que já estava vazio na última rodada boa. Item só no Path2
        reprova: pode ter sido apagado no disco, e a união o traria de volta.
        Remoto vazio também: perder tudo lá pede uma pessoa, não um reenvio.
        """
        return not (self.only_path2 or self.overwrites or self.remote_emptied)

    @property
    def remote_emptied(self) -> bool:
        """True se o disco tem itens e o remoto, nenhum."""
        return bool(self.only_path1) and not (
            self.only_path2 or self.overwrites or self.identical
        )

    @property
    def is_noop(self) -> bool:
        """True se as duas árvores já batem (nada a fazer)."""
        return not self.only_path1 and not self.only_path2 and not self.overwrites


def _parse_mtime(raw: str) -> float:
    # rclone emite RFC3339 com nanossegundos e offset: 2026-08-26T14:19:31.000000000+0000
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+0000"
    # datetime.fromisoformat (< 3.11) não aceita offset sem `:` nem 9 dígitos de
    # fração — normaliza ambos.
    m = re.match(r"^(.*?)(?:\.(\d+))?([+-]\d{2}):?(\d{2})$", text)
    if not m:
        raise ListingParseError(f"mtime não reconhecido: {raw!r}")
    base, frac, oh, om = m.groups()
    micros = (frac or "0")[:6].ljust(6, "0")
    try:
        dt = datetime.fromisoformat(f"{base}.{micros}{oh}:{om}")
    except ValueError as exc:  # pragma: no cover - defensivo
        raise ListingParseError(f"mtime não reconhecido: {raw!r}") from exc
    return dt.timestamp()


def parse_listing(path: Path) -> dict[str, Entry]:
    """Lê um `.lst` do bisync e devolve {path: Entry}.

    Levanta ListingParseError em ausência/ilegibilidade/formato inesperado —
    o chamador trata como "não provado seguro" (fail-safe), nunca como vazio.
    """
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ListingParseError(f"não foi possível ler {path}: {exc}") from exc

    entries: dict[str, Entry] = {}
    saw_header = False
    for lineno, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        if line.startswith(_HEADER_PREFIX):
            saw_header = True
            continue
        if line.startswith("#"):
            continue
        m = _ENTRY_RE.match(line)
        if m is None:
            raise ListingParseError(f"{path}:{lineno}: linha não reconhecida: {line!r}")
        entries[m["path"]] = Entry(
            kind=m["kind"],
            size=int(m["size"]),
            mtime=_parse_mtime(m["mtime"]),
            path=m["path"],
        )

    if not saw_header:
        raise ListingParseError(f"{path}: cabeçalho '{_HEADER_PREFIX}' ausente")
    return entries


def _by_nfc(entries: dict[str, Entry]) -> tuple[dict[str, Entry], set[str]]:
    """Reindexa por nome em NFC, como o rclone casa nomes; devolve também os repetidos."""
    out: dict[str, Entry] = {}
    clashes: set[str] = set()
    for path, entry in entries.items():
        key = unicodedata.normalize("NFC", path)
        if key in out:
            clashes.add(key)
        out[key] = entry
    return out, clashes


def compare_listings(
    path1: dict[str, Entry],
    path2: dict[str, Entry],
    modify_window: float = DEFAULT_MODIFY_WINDOW_SECONDS,
) -> Divergence:
    """Classifica a divergência entre dois listings já parseados.

    Diretórios presentes em um só lado contam como adição (o resync faz mkdir);
    um diretório nunca é "sobrescrito", então pares de diretório são ignorados na
    detecção de overwrite.
    """
    result = Divergence()
    path1, clashes1 = _by_nfc(path1)
    path2, clashes2 = _by_nfc(path2)
    # Dois nomes do mesmo lado que só diferem na forma Unicode: par ambíguo, reprova.
    clashes = clashes1 | clashes2
    result.overwrites.extend(sorted(clashes))
    path1 = {p: e for p, e in path1.items() if p not in clashes}
    path2 = {p: e for p, e in path2.items() if p not in clashes}

    for p in sorted(path1.keys() - path2.keys()):
        result.only_path1.append(p)
    for p in sorted(path2.keys() - path1.keys()):
        result.only_path2.append(p)

    for p in sorted(path1.keys() & path2.keys()):
        e1, e2 = path1[p], path2[p]
        if e1.is_dir or e2.is_dir:
            # Um lado vira diretório e o outro arquivo é anomalia estrutural, não
            # um overwrite de conteúdo — trata como divergência para não passar batido.
            if e1.is_dir != e2.is_dir:
                result.overwrites.append(p)
            else:
                result.identical += 1
            continue
        if e1.size != e2.size or abs(e1.mtime - e2.mtime) >= modify_window:
            result.overwrites.append(p)
        else:
            result.identical += 1

    return result


def classify_dry_run(
    workdir: Path,
    modify_window: float = DEFAULT_MODIFY_WINDOW_SECONDS,
) -> Divergence:
    """Localiza os `.lst-dry` que o dry-run escreveu em `workdir` e classifica.

    O nome do arquivo é derivado pelo rclone a partir do par local/remote e varia
    com a versão — por isso localizamos por glob num workdir exclusivo do dry-run,
    em vez de reconstruir o nome (mesma razão pela qual `sync_engine` mantém um
    marker próprio).
    """
    p1 = sorted(workdir.glob("*.path1.lst-dry"))
    p2 = sorted(workdir.glob("*.path2.lst-dry"))
    if len(p1) != 1 or len(p2) != 1:
        raise ListingParseError(
            f"esperado exatamente 1 listing por lado em {workdir}; "
            f"encontrado path1={len(p1)}, path2={len(p2)}"
        )
    return compare_listings(parse_listing(p1[0]), parse_listing(p2[0]), modify_window)
