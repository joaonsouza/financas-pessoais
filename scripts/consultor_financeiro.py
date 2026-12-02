"""CLI somente leitura do agente consultor financeiro.

Uso:
    uv run python -m scripts.consultor_financeiro raio-x [--db PATH] [--hoje AAAA-MM-DD] [--formato json|resumo]
    uv run python -m scripts.consultor_financeiro simular [--valor REAIS] [--taxa-parcelamento PCT] ...
    uv run python -m scripts.consultor_financeiro init-perfil [--forcar]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from app.core.dinheiro import formatar_reais
from app.core.relogio import hoje as hoje_padrao
from app.db import caminho_db_padrao
from app.services.consultor import (
    CAMINHO_PERFIL_PADRAO,
    abrir_sessao_ro,
    carregar_perfil,
    gerar_raio_x,
    gerar_template_perfil,
    simular_estrategias,
)


def _garantir_utf8() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")


def _parse_data(texto: str | None) -> date:
    return date.fromisoformat(texto) if texto else hoje_padrao()


def _parse_reais_para_centavos(texto: str | None) -> int | None:
    if texto is None:
        return None
    limpo = texto.strip().replace("R$", "").replace(" ", "")
    if "," in limpo and "." in limpo:
        limpo = limpo.replace(".", "").replace(",", ".")
    elif "," in limpo:
        limpo = limpo.replace(",", ".")
    return int((Decimal(limpo) * Decimal(100)).quantize(Decimal(1)))


def _parse_dec(texto: str | None) -> Decimal | None:
    if texto is None:
        return None
    return Decimal(texto.strip().replace("%", "").replace(",", "."))


def _parse_parcelas(texto: str) -> tuple[int, ...]:
    valores = tuple(int(x.strip()) for x in texto.split(",") if x.strip())
    return valores or (2, 3, 6, 10, 12)


def _formatar_resumo_raio_x(rx: dict) -> str:
    m = rx["meta"]
    c = rx["contas"]
    r = rx["reserva"]
    f = rx["fluxo_diario"]
    p = rx["projecao_mensal"]
    inv = rx["investimentos"]
    linhas = [
        f"=== Raio-X Financeiro ({m['hoje']}) ===",
        f"Saldo líquido atual: {formatar_reais(c['saldo_liquido_atual'])} | Livre: {formatar_reais(c['livre_total_liquido'])}",
        f"Caixinhas disponíveis (fora reserva): {formatar_reais(c['caixinhas_disponiveis_total'])} | Oportunidade: {formatar_reais(c['oportunidade_total'])}",
        f"Reserva: {formatar_reais(r['atual'])} (piso {formatar_reais(r['piso'])} | excedente {formatar_reais(r['excedente_acima_piso'])})",
        f"Fluxo {f['horizonte_dias']}d — pior saldo Livre: {formatar_reais(f['pior_saldo_livre'])} em {f['pior_dia_livre']} (déficit {formatar_reais(f['pico_deficit_livre'])})",
        f"Projeção {p['horizonte_meses']}m — tipo de aperto: {p['tipo_aperto']} | sobra mensal estrutural: {formatar_reais(p['sobra_mensal_estrutural_estimada'])}",
        f"Investimentos: patrimônio {formatar_reais(inv['patrimonio'])} (lucro não realizado {formatar_reais(inv['lucro_nao_realizado'])})",
    ]
    return "\n".join(linhas)


def _formatar_resumo_simulacao(sim: dict) -> str:
    p = sim["parametros"]
    linhas = [
        f"=== Simulação (déficit alvo: {formatar_reais(p['valor_alvo'])}) ===",
        f"Sobra mensal disponível: {formatar_reais(p['sobra_mensal_disponivel'])} | Piso reserva: {formatar_reais(p['piso_reserva'])}",
        "",
        f"{'Cenário':<54} | {'Juros+IOF':>12} | {'Uso Res.':>12} | {'Res. Final':>12} | {'Parcela':>11} | {'Bola?':>5}",
        "-" * 120,
    ]
    for c in sim["cenarios"]:
        linhas.append(
            f"{c['titulo'][:54]:<54} | {formatar_reais(c['custo_juros_iof']):>12} | "
            f"{formatar_reais(c['uso_reserva']):>12} | {formatar_reais(c['reserva_final']):>12} | "
            f"{formatar_reais(c['parcela_mensal']):>11} | {'SIM' if c['risco_bola_de_neve'] else 'não':>5}"
        )
    return "\n".join(linhas)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="consultor_financeiro", description="Consultor financeiro (somente leitura).")
    sub = parser.add_subparsers(dest="comando", required=True)

    def _add_comuns(p: argparse.ArgumentParser) -> None:
        p.add_argument("--db", type=Path, default=None, help="Caminho do banco SQLite (padrão: FINANCAS_DB ou data/financas.db)")
        p.add_argument("--perfil", type=Path, default=None, help="Caminho do perfil JSON (padrão: data/perfil_consultor.json)")
        p.add_argument("--hoje", type=str, default=None, help="Data de referência AAAA-MM-DD")
        p.add_argument("--dias", type=int, default=60, help="Horizonte diário em dias (padrão: 60)")
        p.add_argument("--meses", type=int, default=12, help="Horizonte mensal em meses (padrão: 12)")
        p.add_argument("--formato", choices=("json", "resumo"), default="json")

    p_rx = sub.add_parser("raio-x", help="Gera o raio-X completo do banco (somente leitura).")
    _add_comuns(p_rx)

    p_sim = sub.add_parser("simular", help="Simula e compara estratégias de cobertura de déficit.")
    _add_comuns(p_sim)
    p_sim.add_argument("--valor", type=str, default=None, help="Valor alvo em reais (ex: 10000 ou 10000,50)")
    p_sim.add_argument("--dias-negativo", type=int, default=None, help="Dias no cheque especial")
    p_sim.add_argument("--conta-cheque", type=str, default=None, help="Nome da conta corrente para taxa/limite de cheque especial")
    p_sim.add_argument("--cartao", type=str, default=None, help="Nome do cartão para taxa de parcelamento/rotativo")
    p_sim.add_argument("--parcelas", type=str, default="2,3,6,10,12", help="Prazos de parcelamento separados por vírgula")
    p_sim.add_argument("--taxa-parcelamento", type=str, default=None, help="Taxa % a.m. de parcelamento da fatura")
    p_sim.add_argument("--taxa-cheque", type=str, default=None, help="Taxa % a.m. do cheque especial")
    p_sim.add_argument("--dias-sem-juros", type=int, default=None, help="Dias de carência sem juros no cheque especial")
    p_sim.add_argument("--taxa-rotativo", type=str, default=None, help="Taxa % a.m. do rotativo do cartão")
    p_sim.add_argument("--taxa-emprestimo", type=str, default=None, help="Taxa % a.m. de empréstimo pessoal disponível")
    p_sim.add_argument("--corte-desejos", type=int, default=0, help="Percentual (0-100) de corte em Desejos nos próximos meses")
    p_sim.add_argument("--sem-pausar-metas", action="store_true", help="Não pausar metas voluntárias na simulação")

    p_init = sub.add_parser("init-perfil", help="Cria data/perfil_consultor.json pré-populado com contas/cartões do banco.")
    p_init.add_argument("--db", type=Path, default=None)
    p_init.add_argument("--perfil", type=Path, default=None)
    p_init.add_argument("--forcar", action="store_true", help="Sobrescreve arquivo de perfil existente")

    return parser


def main(argv: list[str] | None = None) -> int:
    _garantir_utf8()
    args = _build_parser().parse_args(argv)
    db_path = args.db if args.db is not None else caminho_db_padrao()
    perfil_path = args.perfil if args.perfil is not None else CAMINHO_PERFIL_PADRAO

    if args.comando == "init-perfil":
        with abrir_sessao_ro(db_path) as s:
            destino = gerar_template_perfil(s, perfil_path, forcar=args.forcar)
        print(json.dumps({"perfil_criado": str(destino)}, ensure_ascii=False))
        return 0

    perfil, carregado = carregar_perfil(perfil_path)
    hoje_ref = _parse_data(args.hoje)

    with abrir_sessao_ro(db_path) as s:
        rx = gerar_raio_x(
            s,
            hoje_ref,
            perfil,
            horizonte_dias=args.dias,
            horizonte_meses=args.meses,
            perfil_carregado=carregado,
        )

    if args.comando == "raio-x":
        if args.formato == "resumo":
            print(_formatar_resumo_raio_x(rx))
        else:
            print(json.dumps(rx, indent=2, ensure_ascii=False))
        return 0

    sim = simular_estrategias(
        rx,
        perfil,
        valor_cobertura=_parse_reais_para_centavos(args.valor),
        dias_negativo=args.dias_negativo,
        conta_cheque=args.conta_cheque,
        cartao_fatura=args.cartao,
        parcelas_fatura=_parse_parcelas(args.parcelas),
        taxa_parcelamento_am_pct=_parse_dec(args.taxa_parcelamento),
        taxa_cheque_especial_am_pct=_parse_dec(args.taxa_cheque),
        dias_sem_juros_cheque=args.dias_sem_juros,
        taxa_rotativo_am_pct=_parse_dec(args.taxa_rotativo),
        taxa_emprestimo_am_pct=_parse_dec(args.taxa_emprestimo),
        incluir_pausa_metas=not args.sem_pausar_metas,
        corte_desejos_pct=args.corte_desejos,
    )

    if args.formato == "resumo":
        print(_formatar_resumo_simulacao(sim))
    else:
        print(json.dumps(sim, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
