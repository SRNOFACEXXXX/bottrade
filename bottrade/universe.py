"""Universo de tokens agrupados por tema (setor).

Os temas traduzem a tese "4ª revolução industrial" em cestas negociáveis na Solana.
O bot NÃO confia na narrativa: ele só aloca no setor cujo preço está confirmando a tese
(momentum ajustado por risco). Narrativa sem preço = fica de fora.

ATENÇÃO: confira os endereços (mint) antes do modo real. O modo real também os valida
na API de tokens da Jupiter e se recusa a operar se símbolo/decimais não baterem.
"""
from __future__ import annotations

from dataclasses import dataclass

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL_MINT = "So11111111111111111111111111111111111111112"


@dataclass(frozen=True)
class Token:
    symbol: str
    sector: str
    mint: str | None
    decimals: int
    kraken: str | None = None
    coingecko: str | None = None
    tradable: bool = True


SECTORS = {
    "infra_l1": "Infraestrutura base (blockchain de alta performance)",
    "ia_computacao": "IA e computação descentralizada (GPU, dados para IA)",
    "depin_iot": "Infraestrutura física descentralizada: IoT, telecom 5G",
    "dados_oraculos": "Dados de mercado em tempo real / oráculos",
    "defi_infra": "Infraestrutura financeira on-chain (roteamento, staking, liquidez)",
}

TOKENS: tuple[Token, ...] = (
    Token("SOL", "infra_l1", SOL_MINT, 9, "SOLUSD", "solana"),
    Token("RENDER", "ia_computacao", "rndrizKT3MK1iimdxRdWabcF7Zg7AR5T4nud4EkHBof", 8, "RENDERUSD", "render-token"),
    Token("IO", "ia_computacao", "BZLbGTNCSFfoth2GYDtwr7e4imWzpR5jqcUuGEwr646K", 8, "IOUSD", "io-net"),
    Token("GRASS", "ia_computacao", "Grass7B4RdKfBCjTKgSqnXkqjwiGvQyFbuSCUJr3XXjs", 9, "GRASSUSD", "grass"),
    Token("NOS", "ia_computacao", "nosXBVoaCTtYdLvKY6Csb4AC8JCdQKKAaWYtx2ZMoo7", 6, None, "nosana"),
    Token("HNT", "depin_iot", "hntyVP6YFm1Hg25TN9WGLqM12b8TQmcknKrdu1oxWux", 8, "HNTUSD", "helium"),
    Token("MOBILE", "depin_iot", "mb1eu7TzEc71KxDpsmsKoucSSuuoGLv1drys1oP2jh6", 6, None, "helium-mobile"),
    Token("PYTH", "dados_oraculos", "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3", 6, "PYTHUSD", "pyth-network"),
    Token("JUP", "defi_infra", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", 6, "JUPUSD", "jupiter-exchange-solana"),
    Token("JTO", "defi_infra", "jtojtomepa8beP8AuQc6eXt5FriJwfFMwQx2v2f9mCL", 9, "JTOUSD", "jito-governance-token"),
    Token("RAY", "defi_infra", "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R", 6, "RAYUSD", "raydium"),
)

# Referências de regime de mercado (não negociadas)
BTC = Token("BTC", "referencia", None, 8, "XBTUSD", "bitcoin", tradable=False)

BY_SYMBOL = {t.symbol: t for t in (*TOKENS, BTC)}


def tradable(symbols: list[str] | None = None) -> list[Token]:
    toks = [t for t in TOKENS if t.tradable]
    if symbols:
        wanted = {s.upper() for s in symbols}
        toks = [t for t in toks if t.symbol in wanted]
    return toks
