"""Parser/matcher de regras (sem IA).

Fluxo de ``analisar``:
1. Normaliza o texto (minúsculas, sem acento, letras "estilizadas" → ASCII,
   "s25+" → "s25 plus", "s25u" → "s25 ultra") e remove URLs.
2. Extrai todos os preços com o contexto de cada um (parcela, total parcelado,
   preço "de" riscado, desconto/cashback a ignorar, à vista).
3. Para cada produto da config: acha ocorrências de ``incluir`` que não sejam
   variantes (``excluir`` logo depois do termo) nem acessórios
   (``exclusoes_globais`` na mesma linha), escolhe os preços associados e aplica
   a faixa de sanidade ``preco_min``.

Calibrado para errar avisando a mais: na dúvida, casa e marca ``duvidas``.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache

from .config import Produto

# --------------------------------------------------------------- normalização
_URL_RE = re.compile(r"(?:https?://|www\.)\S+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)+/\S*", re.IGNORECASE)
_MODELO = r"[a-z]\s?\d{1,3}"  # s25, s 25, a55, g84...


# Versaletes ("ꜱᴍᴀʀᴛᴘʜᴏɴᴇ") não são convertidas pelo NFKD.
_VERSALETES = str.maketrans(
    "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘꞯʀꜱᴛᴜᴠᴡʏᴢ",
    "abcdefghijklmnopqrstuvwyz",
)


def normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFKD", texto.translate(_VERSALETES))
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = _URL_RE.sub(" ", t)
    t = re.sub(r"[ \t ​]+", " ", t)
    # sufixos colados no modelo: s25+ / s25u / s25fe / s25ultra
    t = re.sub(rf"\b({_MODELO}) ?\+", r"\1 plus ", t)
    t = re.sub(rf"\b({_MODELO})(?:u|ultra)\b", r"\1 ultra", t)
    t = re.sub(rf"\b({_MODELO})(fe|plus|edge|pro|lite)\b", r"\1 \2", t)
    t = re.sub(r" +", " ", t)
    return "\n".join(linha.strip() for linha in t.split("\n"))


@lru_cache(maxsize=512)
def termo_regex(termo: str) -> re.Pattern:
    """Regex de um termo da config, com limites de palavra.

    Aceita espaço/hífen opcional entre letra e número ("s25" casa "s 25" e "s-25")
    e qualquer separador entre palavras. Não casa "s250" nem "gs25".
    """
    t = normalizar(termo).strip()
    partes = []
    for i, ch in enumerate(t):
        if ch == " ":
            partes.append(r"[\s-]+")
            continue
        if i > 0 and t[i - 1] != " " and (t[i - 1].isalpha() != ch.isalpha()) and ch.isalnum() and t[i - 1].isalnum():
            partes.append(r"[\s-]?")
        partes.append(re.escape(ch))
    return re.compile(r"(?<![a-z0-9])" + "".join(partes) + r"(?![a-z0-9])")


# -------------------------------------------------------------------- preços
@dataclass(frozen=True)
class Preco:
    linha: int
    valor: float
    tipo: str  # "avista" | "parcela" | "total_parcelado" | "x_ambiguo" | "ignorar" | "de"
    parcelas: int | None = None
    sem_juros: bool | None = None
    explicito: bool = True  # tinha "R$"


_NUM_RE = re.compile(
    r"(?P<rs>(?:r\$|rs\$?|brl)\s*)?(?<![\d.,])(?P<num>\d{1,3}(?:\.\d{3})+|\d+)(?:,(?P<cent>\d{1,2}))?(?![\d])"
)
_UNIDADE_RE = re.compile(
    r"^\s?(?:gb|tb|mb|mah|mp|hz|ghz|mhz|w\b|mm|cm|m\b|pol|\"|''|%|x\b|vezes|°|k\b|g\b|nits|fps|anos?\b"
    r"|mes|meses|dias?\b|h\b|hrs?\b|horas?|min\b|unid|pcs|pecas|und|v\b|ml|l\b|kg|ate\s+\d)"
)
_ANTES_PARCELA_RE = re.compile(r"(\d{1,2})\s?(?:x|vezes)\s*(?:de\s*)?(?:r\$|rs)?\s*$")
_DEPOIS_PARCELAS_RE = re.compile(
    r"^\s*(?:,|-)?\s*(?P<em>(?:em|parcelado em|ou em)\s*(?:ate\s*)?|ate\s*)?(?P<n>\d{1,2})\s?(?:x|vezes|parcelas)(?![a-z0-9])"
)
_LINHA_SO_PARCELAS_RE = re.compile(r"^(?:ou\s*)?(?:em|parcelado em)?\s*(?:ate\s*)?(\d{1,2})\s?(?:x|vezes)(?![a-z0-9])")
_ANTES_DE_RE = re.compile(r"(?:^|[\s:(])(?:de|antes|era|preco normal|de:)\s*(?:r\$|rs)?\s*$")
_ANTES_IGNORAR_RE = re.compile(
    r"(?:economiz\w*|economia|desconto|desc\.?|cashback|frete|off|cupom de|ganhe|ganha|volta|bonus|"
    r"menos|compras? (?:a partir de|acima de)|acima de|minimo|limite|saldo|credito|"
    r"reembolso|abaixou|caiu|baixou|"
    # estatística de outro período ("Menor preço em 90 dias: R$ ...", "Mediana: R$ ...")
    r"(?:menor|maior) preco (?:em|dos|nos|de) (?:ultimos )?\d+ dias:?|median\w*.*|media\b.*)\s*(?:de\s*)?(?:r\$|rs)?\s*$"
)
_DEPOIS_IGNORAR_RE = re.compile(r"^\s*(?:de desconto|off\b|de cashback|em cashback|de volta|de economia|a menos)")
_POR_RE = re.compile(r"(?:^|\s)(?:por|pix|apenas|so|sai a|sai por|saindo por|valor)\s*:?\s*$")


def _sem_juros(trecho: str) -> bool | None:
    if re.search(r"\bs(?:em|/)\s?juros\b", trecho):
        return True
    if re.search(r"\bcom juros\b", trecho):
        return False
    return None


def extrair_precos(linhas: list[str], valores_riscados: frozenset[float] = frozenset()) -> list[Preco]:
    precos: list[Preco] = []
    for li, linha in enumerate(linhas):
        for m in _NUM_RE.finditer(linha):
            num, cent, rs = m.group("num"), m.group("cent"), m.group("rs")
            antes = linha[: m.start()]
            depois = linha[m.end() :]
            pontuado = "." in num
            if not rs:
                if _UNIDADE_RE.match(depois):
                    continue
                # número solto só vale com cara de preço: 3.299 / 3299,90 / "por 3299"
                if not (pontuado or cent or _POR_RE.search(antes)):
                    continue
                # parece hora/data/telefone
                if re.search(r"[:/]\s*$", antes) and not _POR_RE.search(antes):
                    continue
            valor = int(num.replace(".", "")) + (int(cent.ljust(2, "0")) / 100 if cent else 0.0)
            if valor <= 0:
                continue
            explicito = bool(rs)
            trecho_juros = linha + " " + (linhas[li + 1] if li + 1 < len(linhas) else "")
            sj = _sem_juros(trecho_juros)

            mp = _ANTES_PARCELA_RE.search(antes)
            if mp:
                precos.append(Preco(li, valor, "parcela", int(mp.group(1)), sj, explicito))
                continue
            if _ANTES_IGNORAR_RE.search(antes) or _DEPOIS_IGNORAR_RE.match(depois):
                precos.append(Preco(li, valor, "ignorar", explicito=explicito))
                continue
            if valor in valores_riscados or (
                _ANTES_DE_RE.search(antes) and re.search(r"\bpor\b", linha[m.end() :] + " " + " ".join(linhas[li + 1 : li + 3]))
            ):
                precos.append(Preco(li, valor, "de", explicito=explicito))
                continue
            md = _DEPOIS_PARCELAS_RE.match(depois)
            if md:
                tipo = "total_parcelado" if md.group("em") else "x_ambiguo"
                precos.append(Preco(li, valor, tipo, int(md.group("n")), sj, explicito))
                continue
            if not depois.strip() and li + 1 < len(linhas):
                ms = _LINHA_SO_PARCELAS_RE.match(linhas[li + 1])
                if ms and not _NUM_RE.search(linhas[li + 1][ms.end() :]):
                    precos.append(Preco(li, valor, "total_parcelado", int(ms.group(1)), sj, explicito))
                    continue
            precos.append(Preco(li, valor, "avista", explicito=explicito))
    return precos


# ------------------------------------------------------------------ matching
@dataclass
class Ocorrencia:
    produto: str
    preco_avista: float | None = None
    parcelas: int | None = None
    valor_parcela: float | None = None
    preco_parcelado_total: float | None = None
    sem_juros: bool | None = None
    dentro_do_limite: bool = False
    duvidas: list[str] = field(default_factory=list)

    @property
    def certeza_alta(self) -> bool:
        return self.dentro_do_limite and not self.duvidas


_BRINDE_RE = re.compile(r"\b(?:brinde|gratis|de presente|ganhe|acompanha|\+ ?capa|com capa)\b")
_PALAVRA_RE = re.compile(r"[a-z0-9]+")
# Linha que descreve o aparelho (e não só um título tipo "PRECINHO NO S25!!")
_LINHA_FORTE_RE = re.compile(
    r"\b\d+ ?(?:gb|tb)\b|\b(?:galaxy|samsung|iphone|apple|xiaomi|redmi|poco|motorola|moto|"
    r"celular|smartphone)\b"
)


def _ocorrencias_produto(
    linhas: list[str], produto: Produto, exclusoes_globais: tuple[str, ...]
) -> tuple[set[int], set[int], bool]:
    """Retorna (linhas com o produto 'limpo', linhas com variante/acessório, houve_variante)."""
    limpas: set[int] = set()
    sujas: set[int] = set()
    variante = False
    inc = [termo_regex(t) for t in produto.incluir]
    exc = [termo_regex(t) for t in produto.excluir]
    glob = [termo_regex(t) for t in exclusoes_globais]
    for li, linha in enumerate(linhas):
        for rx in inc:
            for m in rx.finditer(linha):
                # janela: o termo + as 2 palavras seguintes ("s25 ultra", "s25 5g fe")
                fim = m.end()
                for w in list(_PALAVRA_RE.finditer(linha, m.end()))[:2]:
                    fim = w.end()
                janela = linha[m.start() : fim]
                if any(e.search(janela) for e in exc):
                    variante = True
                    sujas.add(li)
                    continue
                # acessório: termo global antes do produto na linha, ou em qualquer
                # lugar da linha quando não é "brinde"
                antes = linha[: m.start()]
                if any(g.search(antes) for g in glob) or (
                    any(g.search(linha) for g in glob) and not _BRINDE_RE.search(linha)
                ):
                    sujas.add(li)
                    continue
                limpas.add(li)
    # Título genérico ("PRECINHO NO S25!!") + produto real numa variante
    # ("Galaxy S25 FE 128GB"): vale a variante.
    if variante and limpas and not any(_LINHA_FORTE_RE.search(linhas[li]) for li in limpas):
        return set(), sujas, variante
    return limpas, sujas - limpas, variante


def _avaliar(produto: Produto, precos: list[Preco]) -> Ocorrencia:
    oc = Ocorrencia(produto.nome)
    pmin = produto.preco_min

    avista = [p.valor for p in precos if p.tipo == "avista" and p.valor >= pmin]
    parcelados: list[tuple[float, int, float | None, bool | None]] = []  # total, n, parcela, sj
    for p in precos:
        if p.tipo == "parcela" and p.parcelas:
            total = round(p.valor * p.parcelas, 2)
            if total >= pmin and p.valor < pmin:
                parcelados.append((total, p.parcelas, p.valor, p.sem_juros))
        elif p.tipo == "total_parcelado" and p.parcelas and p.valor >= pmin:
            parcelados.append((p.valor, p.parcelas, round(p.valor / p.parcelas, 2), p.sem_juros))
        elif p.tipo == "x_ambiguo" and p.parcelas:
            # "R$ 549,90 10x": parcela se o valor sozinho é baixo demais para o produto
            if p.valor < pmin and p.valor * p.parcelas >= pmin:
                parcelados.append((round(p.valor * p.parcelas, 2), p.parcelas, p.valor, p.sem_juros))
            elif p.valor >= pmin:
                parcelados.append((p.valor, p.parcelas, round(p.valor / p.parcelas, 2), p.sem_juros))
            oc.duvidas.append("parcelamento ambíguo")

    if avista:
        oc.preco_avista = min(avista)
        if any(p.tipo == "avista" and not p.explicito and p.valor == oc.preco_avista for p in precos):
            oc.duvidas.append("preço sem R$")
        if len(set(avista)) > 2:
            oc.duvidas.append("vários preços")
    if parcelados:
        # prefere sem juros (ou não informado) e, entre eles, o menor total
        sem = [x for x in parcelados if x[3] is not False] or parcelados
        total, n, parcela, sj = min(sem, key=lambda x: x[0])
        oc.preco_parcelado_total, oc.parcelas, oc.valor_parcela, oc.sem_juros = total, n, parcela, sj

    if oc.preco_avista is None and oc.preco_parcelado_total is None:
        oc.duvidas.append("sem preço identificado")

    ok_avista = (
        oc.preco_avista is not None and produto.preco_max is not None and oc.preco_avista <= produto.preco_max
    )
    ok_parc = (
        oc.preco_parcelado_total is not None
        and produto.preco_max_parcelado is not None
        and oc.preco_parcelado_total <= produto.preco_max_parcelado
    )
    oc.dentro_do_limite = ok_avista or ok_parc
    return oc


def mesma_oferta(a: Ocorrencia, b: Ocorrencia, tolerancia: float = 1.0) -> bool:
    """Repostagem da mesma oferta: algum preço igual (diferença de centavos não conta).

    Compara à vista e total parcelado cruzados: um grupo posta "R$ 3.229,76" e
    outro "R$ 3.229,76 em 10x" para o mesmo anúncio.
    """
    pa = [v for v in (a.preco_avista, a.preco_parcelado_total) if v is not None]
    pb = [v for v in (b.preco_avista, b.preco_parcelado_total) if v is not None]
    return any(abs(x - y) <= tolerancia for x in pa for y in pb)


def valores_riscados(trechos: list[str] | None) -> frozenset[float]:
    if not trechos:
        return frozenset()
    linhas = [normalizar(t) for t in trechos]
    return frozenset(p.valor for p in extrair_precos(linhas))


def analisar(
    texto: str,
    produtos: tuple[Produto, ...] | list[Produto],
    exclusoes_globais: tuple[str, ...] = (),
    riscados: list[str] | None = None,
) -> list[Ocorrencia]:
    if not texto:
        return []
    linhas = normalizar(texto).split("\n")
    precos: list[Preco] | None = None
    out = []
    for produto in produtos:
        limpas, sujas, variante = _ocorrencias_produto(linhas, produto, exclusoes_globais)
        if not limpas:
            continue
        if produto.exigir:
            inteiro = "\n".join(linhas)
            if not all(any(termo_regex(t).search(inteiro) for t in grupo) for grupo in produto.exigir):
                continue
        if precos is None:
            precos = extrair_precos(linhas, valores_riscados(riscados))
        # preços na(s) linha(s) do produto; se não houver, no resto da mensagem
        # (menos as linhas de variantes/acessórios)
        da_linha = [p for p in precos if p.linha in limpas]
        if da_linha:
            escolhidos = da_linha
            # preço parcelado costuma vir na linha seguinte
            escolhidos += [
                p for p in precos
                if p.linha - 1 in limpas and p.linha not in sujas and p.tipo != "avista" and p not in da_linha
            ]
        else:
            escolhidos = [p for p in precos if p.linha not in sujas]
        oc = _avaliar(produto, escolhidos)
        if variante:
            oc.duvidas.append("mensagem cita outras variantes")
        out.append(oc)
    return out
