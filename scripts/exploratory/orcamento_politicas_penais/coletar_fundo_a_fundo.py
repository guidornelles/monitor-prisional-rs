"""Public FUNPEN plans and bank-movement evidence, with no inferred balances.

Program year is a cohort, not the date money was received or spent. The API's
current plan values are never presented as historical annual commitments.
"""
from __future__ import annotations
import hashlib
import json
import unicodedata
from collections import defaultdict
from decimal import Decimal
from datetime import datetime, timezone
from urllib.parse import urlencode
from coletar_complementos import fetch, write_csv, ROOT

BASE = "https://api-publica.transferegov.gestao.gov.br/fundoafundo"
OUT = ROOT / "outputs/tabelas/orcamento_politicas_penais_2017_2025/federal"
SOURCES = []


def fold(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value or "") if not unicodedata.combining(c)).upper()


def classify_movement(m):
    description = fold(m.get("descricao"))
    counterpart = fold(m.get("contraparte_nome_api"))
    if "CANCEL" in description or "ESTORN" in description:
        return "estorno_ou_cancelamento_a_verificar"
    if "RESGATE" in description:
        return "resgate_de_aplicacao_nao_e_novo_repasse"
    if "APLIC" in description:
        return "aplicacao_financeira_nao_e_despesa_final"
    if m.get("tipo_operacao") == "C" and m.get("contraparte_tipo_api") == "CNPJ" and "MINISTERIO DA JUSTICA" in counterpart and "ORDEM" in description and "BANC" in description:
        return "credito_mjsp_identificado"
    return "outro_movimento_sem_classificacao_de_execucao"


def page_all(endpoint, **params):
    rows = []
    page = 1
    while True:
        query = {**params, "pagina": page, "tamanho_da_pagina": 1000}
        url = BASE + endpoint + "?" + urlencode(query)
        key = hashlib.sha256(url.encode()).hexdigest()[:18]
        raw = fetch(url, f"faf_{endpoint.strip('/')}_{key}.json")
        obj = json.loads(raw)
        if not isinstance(obj, dict) or not isinstance(obj.get("data"), list):
            raise ValueError(f"Unexpected FaF schema: {url}")
        if obj.get("page_number") != page:
            raise ValueError(f"FaF returned a different page than requested: {url}")
        SOURCES.append({"url": url, "sha256": hashlib.sha256(raw).hexdigest(), "registros": len(obj["data"]), "total_items": obj.get("total_items"), "page_number": obj.get("page_number")})
        rows.extend(obj["data"])
        if page >= obj["total_pages"]:
            if len(rows) != obj["total_items"]:
                raise ValueError(f"FaF pagination incomplete: {url}")
            return rows
        page += 1


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    programs = page_all("/programas", id_fundo_programa=36)
    lookup = {p["id_programa"]: p for p in programs}
    plans, bank_rows, movements, reports = [], [], [], []
    errors = []
    seen_accounts = {}
    account_plans = defaultdict(set)
    for uf in ("RS", "SP", "MG"):
        found = page_all("/planos-acao", uf_ente_recebedor_plano_acao=uf, id_fundo_repassador_plano_acao=36)
        for p in found:
            program = lookup.get(p["id_programa"], {})
            year = program.get("ano_programa")
            if year is None or not 2017 <= year <= 2025:
                continue
            plan_id = p["id_plano_acao"]
            record = {"uf": uf, "ano_programa_coorte": year, "id_plano": plan_id,
                      "codigo_plano": p.get("codigo_plano_acao"), "programa": program.get("nome_programa"),
                      "recebedor": p.get("nome_ente_recebedor_plano_acao"),
                      "tipo_recebedor": p.get("descricao_tipo_unidade_ente_plano_acao"),
                      "vigencia_inicio": p.get("data_inicio_vigencia_plano_acao"), "vigencia_fim": p.get("data_fim_vigencia_plano_acao"),
                      "situacao_atual": p.get("situacao_plano_acao"), "repasse_previsto_atual": p.get("valor_total_repasse_plano_acao"),
                      "recursos_proprios_previstos_atual": p.get("valor_recursos_proprios_plano_acao"),
                      "valor_total_plano_atual": p.get("valor_total_plano_acao"),
                      "objetivo": p.get("objetivos_plano_acao"),
                      "observacao": "Posicao atual do plano por ano do programa; nao representa repasse recebido nem execucao anual",
                      "fonte_url": BASE + "/planos-acao?" + urlencode({"id_plano_acao": plan_id})}
            plans.append(record)
            try:
                banks = page_all("/planos-acao-dados-bancarios", id_plano_acao=plan_id)
                report = page_all("/relatorios-gestao", id_plano_acao=plan_id)
                for r in report:
                    reports.append({"uf": uf, "id_plano": plan_id, "id_relatorio": r.get("id_relatorio_gestao"),
                                    "data_relatorio": r.get("data_relatorio_gestao"), "tipo": r.get("tipo_relatorio_gestao"),
                                    "situacao": r.get("situacao_relatorio_gestao"), "valor_executado_declarado": r.get("valor_executado_relatorio_gestao"),
                                    "observacao": "Valor declarado do relatorio; natureza cumulativa deve ser verificada antes de obter fluxo anual"})
                for b in banks:
                    account = b.get("id_agencia_conta")
                    account_plans[account].add(plan_id)
                    bank_rows.append({"uf": uf, "id_plano": plan_id, "id_agencia_conta": account,
                                      "data_abertura": b.get("data_abertura_conta_plano_acao_dado_bancario"),
                                      "situacao": b.get("situacao_conta_plano_acao_dado_bancario"),
                                      "saldo_atual_api": b.get("saldo_final_conta_plano_acao_dado_bancario"),
                                      "observacao": "Posicao atual sem data historica de saldo; excluida de serie anual de saldos"})
                    if account is None:
                        continue
                    if account in seen_accounts:
                        if seen_accounts[account] != plan_id:
                            errors.append({"uf": uf, "id_plano": plan_id, "problema": "conta_compartilhada_entre_planos", "outro_plano": seen_accounts[account]})
                        continue
                    seen_accounts[account] = plan_id
                    # Keep all observed operation descriptions. No credit/debit
                    # interpretation or annual execution is inferred here.
                    for m in page_all("/gestao-financeira-lancamentos", id_agencia_conta=account):
                        date = m.get("data_lancamento_gestao_financeira") or ""
                        event = m.get("data_evento_lancamento_gestao_financeira") or ""
                        if date[:4].isdigit() and 2017 <= int(date[:4]) <= 2025:
                            movements.append({"uf": uf, "id_plano": plan_id, "id_agencia_conta": account,
                                              "id_lancamento": m.get("id_lancamento_gestao_financeira"), "data_lancamento": date,
                                              "data_evento": event, "tipo_operacao": m.get("tipo_operacao_gestao_financeira"),
                                              "descricao_tipo_operacao": m.get("descricao_tipo_operacao_gestao_financeira"),
                                              "descricao": m.get("descricao_gestao_financeira"), "valor": m.get("valor_lancamento_gestao_financeira"),
                                              "origem_solicitacao": m.get("origem_solicitacao_gestao_financeira"),
                                              "contraparte_nome_api": m.get("nome_favorecido_gestao_financeira"),
                                              "contraparte_tipo_api": m.get("descricao_tipo_favorecido_gestao_financeira"),
                                              "categoria": m.get("caminho_categoria_despesa_lancamento_gestao_financeira"),
                                              "observacao": "Lancamento bancario observado; classificacao contabil e conciliacao anual pendentes"})
            except Exception as e:
                errors.append({"uf": uf, "id_plano": plan_id, "problema": str(e)})
        print(json.dumps({"uf": uf, "planos_no_periodo": sum(p["uf"] == uf for p in plans), "movimentos_2017_2025": sum(m["uf"] == uf for m in movements)}, ensure_ascii=False), flush=True)
    plan_lookup = {p["id_plano"]: p for p in plans}
    seen_ids = set()
    annual = defaultdict(lambda: {"valor": Decimal(0), "ids": [], "contas": set()})
    for m in movements:
        key = m["id_lancamento"]
        if key in seen_ids:
            raise ValueError(f"Duplicated bank movement: {key}")
        seen_ids.add(key)
        related = account_plans[m["id_agencia_conta"]]
        m["planos_vinculados_conta"] = ";".join(str(x) for x in sorted(related))
        m["vinculo_plano"] = "conta_exclusiva" if len(related) == 1 else "conta_compartilhada_sem_rateio"
        m["tipo_recebedor"] = plan_lookup[m["id_plano"]]["tipo_recebedor"]
        if len({plan_lookup[x]["uf"] for x in related}) != 1 or len({plan_lookup[x]["tipo_recebedor"] for x in related}) != 1:
            raise ValueError("Shared bank account has incompatible beneficiary scopes")
        m["id_plano_consulta"] = m["id_plano"]
        if len(related) > 1:
            m["id_plano"] = None
        classification = classify_movement(m)
        m["classificacao_observada"] = classification
        if classification == "credito_mjsp_identificado" and m["tipo_recebedor"] == "Ente Estadual/Distrital":
            a = annual[(m["uf"], int(m["data_lancamento"][:4]))]
            a["valor"] += Decimal(str(m["valor"]))
            a["ids"].append(key)
            a["contas"].add(m["id_agencia_conta"])
    annual_rows = []
    for uf in ("RS", "SP", "MG"):
        for year in range(2017, 2026):
            a = annual.get((uf, year))
            annual_rows.append({"uf": uf, "ano": year,
                                "creditos_mjsp_identificados": float(a["valor"]) if a else None,
                                "lancamentos_credito_identificados": len(a["ids"]) if a else None,
                                "contas_identificadas": len(a["contas"]) if a else None,
                                "ids_lancamentos": ";".join(str(x) for x in sorted(a["ids"])) if a else "",
                                "cobertura": "Contas estaduais FUNPEN localizadas na API; serie parcial, sem certificacao de todos os repasses",
                                "fonte_url": BASE + "/docs",
                                "observacao": "Soma de creditos tipo C, ordem bancaria e contraparte MJSP; exclui resgates/aplicacoes/cancelamentos; nao somar a despesa estadual"})
    write_csv(OUT / "planos_funpen_posicao_atual.csv", plans)
    write_csv(OUT / "contas_funpen_posicao_atual.csv", bank_rows)
    write_csv(OUT / "lancamentos_funpen_2017_2025.csv", movements)
    write_csv(OUT / "relatorios_funpen_posicao_atual.csv", reports)
    write_csv(OUT / "creditos_mjsp_identificados_uf_ano.csv", annual_rows)
    manifest = {"consultado_em_utc": datetime.now(timezone.utc).isoformat(), "programas_observados": len(programs),
                "anos_programas_observados": sorted({p["ano_programa"] for p in programs}), "planos_2017_2025": len(plans),
                "movimentos_no_periodo": len(movements), "erros": errors, "fontes": SOURCES,
                "limite": "API atual nao comprova cobertura historica integral; ausencia de plano/movimento nao significa zero de repasse ou gasto"}
    (OUT / "manifesto_funpen.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in manifest.items() if k != "fontes"}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
