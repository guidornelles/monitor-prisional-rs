"""Consolida somente recortes demonstrados para a planilha exploratoria.

Nao consulta a rede, nao altera os arquivos de origem e nao promove classificacoes.
Os CSVs de RS ainda nao conciliados nao alimentam o resumo harmonizado.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path


PERIOD = list(range(2017, 2026))
UFS = ["RS", "SP", "MG"]
SP_SCOPE = "SP: administração direta SAP (órgão 38000), sem intraorçamentárias"
RS_SCOPE = "RS: SUSEPE direta (UO1202/0602), BGE sem modalidade91"
RS_CSV_PILOT_YEARS = (2017, 2019)
MG_URL = "https://dados.mg.gov.br/dataset/despesa"
GND = {"1": "Pessoal e encargos sociais", "2": "Juros e encargos da dívida",
       "3": "Outras despesas correntes", "4": "Investimentos",
       "5": "Inversões financeiras", "6": "Amortização da dívida"}
INDICATORS = {
    1: "Dotação inicial e atualizada", 2: "Empenhado, liquidado e pago",
    3: "Execução: liquidado / dotação atualizada", 4: "Composição por grupo de despesa",
    5: "Prioridades das políticas penais", 6: "Origem do financiamento",
    7: "Convênios e fundo a fundo: pactuado, recebido, aplicado e saldos",
    8: "Restos a pagar: obrigações transportadas e pagamentos",
    9: "Evolução real e participação no gasto estadual",
    10: "Despesa corrente anual por pessoa no estoque de junho",
}
CENT = Decimal("0.01")


def dec(value):
    return None if value is None or str(value).strip() == "" else Decimal(str(value))


def money(value):
    value = dec(value)
    return None if value is None else float(value.quantize(CENT, rounding=ROUND_HALF_UP))


def ratio(numerator, denominator):
    numerator, denominator = dec(numerator), dec(denominator)
    return None if numerator is None or denominator in (None, 0) else float(numerator / denominator)


def real(value, factor):
    value = dec(value)
    return None if value is None else money(value * factor)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def consolidate(repo):
    base = repo / "outputs/tabelas/orcamento_politicas_penais_2017_2025"
    out = base / "painel"
    out.mkdir(parents=True, exist_ok=True)
    used = {}

    def read(relative, optional=False):
        path = base / relative
        if not path.exists():
            if optional:
                return []
            raise FileNotFoundError(path)
        used[relative] = {"arquivo": str(path.relative_to(repo)).replace("\\", "/"),
                          "sha256": digest(path), "bytes": path.stat().st_size}
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def read_json(relative, optional=False):
        path = base / relative
        if not path.exists() and optional:
            return {}
        used[relative] = {"arquivo": str(path.relative_to(repo)).replace("\\", "/"),
                          "sha256": digest(path), "bytes": path.stat().st_size}
        return json.loads(path.read_text(encoding="utf-8-sig"))

    ipca = read("complementos/ipca_anual.csv")
    factors = {int(r["ano"]): dec(r["fator_precos_medios_2025"]) for r in ipca}
    dca = read("complementos/dca_totais_estaduais.csv")
    denominators = {(r["uf"], int(r["ano"])): r for r in dca
                    if r["estagio"] == "Despesas Liquidadas"}
    population = {(r["uf"], int(r["ano"])): r for r in read("complementos/populacao_junho.csv")}
    totals = read("sp/sp_totais_anuais.csv")
    groups = read("sp/sp_gnd_anuais.csv")
    detail_sp = read("sp/sp_execucao_fontes.csv")
    programs = [r for r in read("sp/sp_programas_fontes.csv") if r["tipo_fonte"] != "ppa_anual"]
    funding = read("federal/creditos_mjsp_identificados_uf_ano.csv")
    rs_evidence = read_json("rs/bge_evidencias.json", optional=True)
    rs_valid_documents = {(int(r["ano"]), r["url"]) for r in rs_evidence.get("documentos", [])
                          if r.get("sha256") and r.get("paginas", 0) > 0
                          and r.get("pdf_reparado_pelo_leitor") is False}
    rs_doc_all = read("rs/bge_controles_uo.csv", optional=True)
    rs_doc = [r for r in rs_doc_all if (int(r["ano"]), r["url"]) in rs_valid_documents]
    rs_groups = [r for r in read("rs/bge_composicao_gnd_escopos.csv", optional=True)
                 if (int(r["ano"]), r["url"]) in rs_valid_documents
                 and (r["escopo_contabil"] == "inclui_intra" or
                      r["status_conciliacao_modalidades"] == "conciliado_soma_modalidades_com_gnd")]
    rs_semantics = read_json("rs/bge_semantica_realizada.json", optional=True)
    rs_emp_semantics = {int(r["ano"]): r for r in rs_semantics
                        if r.get("evidencias") and all("empenhada" in e.get("trecho", "").casefold()
                                                       for e in r["evidencias"])} if isinstance(rs_semantics, list) else {}
    rs_csv_manifest = read_json("rs/manifesto_fontes.json", optional=True)
    rs_csv_status = read_json("rs/status_execucao.json", optional=True)
    rs_csv_checks = read_json("rs/validacao_aritmetica.json", optional=True)
    rs_csv_valid = (rs_csv_manifest.get("script_version") == "rs-cage-v2" and
                    all(rs_csv_checks.get(k) is True for k in (
                        "somas_analitica_resumo_conferem", "somas_mensal_anual_conferem",
                        "positivos_mais_negativos_igual_liquido", "bloqueio_totais_incompletos_conforme_status")))
    rs_csv = [r for r in read("rs/resumo_anual.csv", optional=True) if rs_csv_valid
              and int(r["ano"]) in RS_CSV_PILOT_YEARS
              and r["status_cobertura"] == "completo_12_meses"
              and r["escopo_contabil"] == "exclui_modalidade_91"
              and rs_csv_status.get("anos", {}).get(r["ano"]) == "completo_12_meses"]
    rs_csv_sources = defaultdict(set)
    for source in rs_csv_manifest.get("artefatos", []):
        rs_csv_sources[int(source["year"])].add(source["url"].split("/resource/")[0])
    mg_partial = [r for r in read("mg/execucao_recortes_anuais.csv", optional=True)
                  if r["recorte"] == "exclusivo_pelo_titulo_proposta"]
    mg_coverage = {int(r["indicador_id"]): r for r in
                   read("mg/matriz_viabilidade_10_indicadores.csv", optional=True)}
    sheets = []

    def sheet(name, headers, rows, numeric, percentages=(), integers=()):
        formats = {h: "#,##0.00" for h in numeric}
        formats.update({h: "0.0%" for h in percentages})
        formats.update({h: "0" for h in integers})
        result = {"name": name, "headers": headers, "rows": rows,
                  "numeric_columns": numeric, "number_formats": formats}
        sheets.append(result)
        return result

    sp_by_year = {int(r["ano"]): r for r in totals}
    current = {int(r["ano"]): r for r in detail_sp if r["nivel"] == "categoria_economica"
               and r["categoria"] == "Despesas Correntes"}
    investments = {int(r["ano"]): r for r in groups if r["gnd"] == "4"}
    summary_rows = []
    for year, r in sorted(sp_by_year.items()):
        denominator = denominators[("SP", year)]
        note = ("Recorte institucional direto; FUNAP apresentada separadamente no BGE. "
                "Pago do exercício não isolado; pago incluindo RAP é campo conjunto publicado. "
                "Participação = liquidado SAP / liquidado estadual DCA sem intra; não representa todas as políticas penais. "
                "IPCA pela média anual, preços médios de 2025. " + (r.get("nota_fonte") or ""))
        summary_rows.append([
            "SP", year, SP_SCOPE, money(r["dotacao_inicial"]), money(r["dotacao_atualizada"]),
            money(r["empenhado"]), money(r["liquidado"]), money(r["pago_orcamento"]),
            money(r["pago_orcamento_mais_restos"]), ratio(r["liquidado"], r["dotacao_atualizada"]),
            money(current[year]["liquidado"]) if year in current else None,
            money(investments[year]["liquidado"]) if year in investments else None,
            real(r["liquidado"], factors[year]), ratio(r["liquidado"], denominator["total_sem_intra"]),
            "Institucional direto; sem intra; comparabilidade interestadual pendente",
            r["source_url"] + " | " + denominator["fonte_url"], note,
            real(r["empenhado"], factors[year])])
    rs_group_by = defaultdict(list)
    for r in rs_groups:
        if r.get("perimetro") == "nucleo_susepe":
            rs_group_by[(int(r["ano"]), r["uo_codigo"], r["escopo_contabil"])].append(r)
    rs_summary_evidence = []
    for control in rs_doc:
        if control.get("perimetro") != "nucleo_susepe":
            continue
        year, unit = int(control["ano"]), control["uo_codigo"]
        inclusive = rs_group_by[(year, unit, "inclui_intra")]
        exclusive = rs_group_by[(year, unit, "exclui_modalidade_91")]
        full_scope = (inclusive and exclusive and
                      {r["gnd_codigo"] for r in inclusive} == {r["gnd_codigo"] for r in exclusive} and
                      sum((dec(r["despesa_autorizada"]) for r in inclusive), Decimal(0)) == dec(control["despesa_autorizada"]) and
                      sum((dec(r["despesa_realizada_pdf"]) for r in inclusive), Decimal(0)) == dec(control["despesa_realizada_pdf"]) and
                      all(r["status_conciliacao_modalidades"] == "conciliado_soma_modalidades_com_gnd" for r in exclusive))
        if not full_scope or year not in rs_emp_semantics:
            continue
        authorized = sum((dec(r["despesa_autorizada"]) for r in exclusive), Decimal(0))
        committed = sum((dec(r["despesa_realizada_pdf"]) for r in exclusive), Decimal(0))
        rs_summary_evidence.append({"ano": year, "uo": unit, "autorizada": str(authorized), "empenhado": str(committed),
                                    "gnd": sorted(r["gnd_codigo"] for r in exclusive), "controle_url": control["url"],
                                    "semantica_url": rs_emp_semantics[year]["url"]})
        summary_rows.append(["RS", year, RS_SCOPE, None, money(authorized), money(committed), None, None,
                             None, None, None, None, None, None,
                             "Autorizada e empenhado BGE semMA91; outras fases ausentes",
                             control["url"] + " | " + rs_emp_semantics[year]["url"],
                             "Realizada do BGE identificada como empenhada pelo volumeI do mesmo exercício. "
                             "MA91 excluída somente após conciliação de todos os GND/modalidades. "
                             "Fixada semMA91, liquidado e pagos ausentes; execução liquidado/dotação e participação liquidada não calculadas. "
                             "Comparação comSP limitada a autorizada/empenhado da administração direta; SUSEPE não é toda política penal. "
                             "CSV e BGE permanecem publicações distintas e não conciliadas nos exemplos. "
                             "Mudança de UO1202/0602 preservada na documentação; sem rateio de administração compartilhada.",
                             real(committed, factors[year])])
    summary_headers = ["UF", "Ano", "Recorte", "Dotação inicial", "Dotação atualizada", "Empenhado",
                       "Liquidado", "Pago do exercício", "Pago incluindo RAP", "Execução",
                       "Despesas correntes", "Investimentos", "Liquidado real 2025",
                       "Participação no gasto estadual", "Cobertura", "Fonte", "Observação", "Empenhado real 2025"]
    summary_rows.sort(key=lambda r: (UFS.index(r[0]), r[1]))
    summary = sheet("resumo_anual", summary_headers, summary_rows, ["Ano"] + summary_headers[3:14] + ["Empenhado real 2025"],
                    percentages=["Execução", "Participação no gasto estadual"], integers=["Ano"])

    composition_rows = []
    for r in sorted(groups, key=lambda r: (int(r["ano"]), int(r["gnd"]))):
        year = int(r["ano"])
        composition_rows.append(["SP", year, SP_SCOPE, GND.get(r["gnd"], r["categoria"]),
                                 money(r["liquidado"]), real(r["liquidado"], factors[year]),
                                 ratio(r["liquidado"], sp_by_year[year]["liquidado"]),
                                 "Grupos publicados no BGE; sem intra", r["source_url"],
                                 "Participação no liquidado do mesmo órgão e ano. Grupos omitidos no PDF não recebem zero inferido."])
    composition = sheet("composicao", ["UF", "Ano", "Recorte", "Grupo de despesa", "Liquidado",
                       "Liquidado real 2025", "Participação", "Cobertura", "Fonte", "Observação"],
                       composition_rows, ["Ano", "Liquidado", "Liquidado real 2025", "Participação"],
                       percentages=["Participação"], integers=["Ano"])

    priority_rows = []
    for r in sorted(programs, key=lambda r: (int(r["ano"]), r["programa_codigo"])):
        year = int(r["ano"])
        priority_rows.append(["SP", year, SP_SCOPE, r["programa_codigo"], r["programa_nome"],
                              "Programa amplo/misto; sem rateio entre prioridades", money(r["liquidado"]),
                              real(r["liquidado"], factors[year]),
                              ratio(r["liquidado"], sp_by_year[year]["liquidado"]),
                              "Parcial: programa não separa as cinco prioridades", r["source_url"],
                              "Programas oficiais; não equivalem a custódia, assistências, trabalho, alternativas e egressos exclusivos. "
                              "Rótulos e perímetros mudam no período; PPA usado só para conferência foi excluído."])
    priorities = sheet("prioridades", ["UF", "Ano", "Recorte", "Programa", "Programa publicado", "Classificação",
                       "Liquidado", "Liquidado real 2025", "Participação", "Cobertura", "Fonte", "Observação"],
                       priority_rows, ["Ano", "Liquidado", "Liquidado real 2025", "Participação"],
                       percentages=["Participação"], integers=["Ano"])

    funding_rows = []
    for r in sorted(funding, key=lambda r: (UFS.index(r["uf"]), int(r["ano"]))):
        year = int(r["ano"])
        funding_rows.append([r["uf"], year, "Contas FUNPEN localizadas na API Transferegov",
                             money(r["creditos_mjsp_identificados"]),
                             real(r["creditos_mjsp_identificados"], factors[year]),
                             int(r["lancamentos_credito_identificados"]) if r["lancamentos_credito_identificados"] else None,
                             int(r["contas_identificadas"]) if r["contas_identificadas"] else None,
                             r["cobertura"], r["fonte_url"],
                             "Créditos bancários identificados parciais; ausência é nula, não zero. "
                             "Não são total de repasses, receita orçamentária ou despesa aplicada; não somar à despesa estadual. "
                             "Planos e saldos atuais não foram atribuídos ao ano de coorte. " + r["observacao"]])
    financing = sheet("financiamento", ["UF", "Ano", "Recorte", "Créditos MJSP identificados",
                      "Créditos MJSP reais 2025", "Lançamentos identificados", "Contas identificadas",
                      "Cobertura", "Fonte", "Observação"], funding_rows,
                      ["Ano", "Créditos MJSP identificados", "Créditos MJSP reais 2025", "Lançamentos identificados", "Contas identificadas"],
                      integers=["Ano", "Lançamentos identificados", "Contas identificadas"])

    rs_rows = []
    for r in sorted(rs_doc, key=lambda r: (int(r["ano"]), r["uo_codigo"])):
        year = int(r["ano"])
        rs_rows.append(["RS", year, r["uo_codigo"], r["uo"], r.get("perimetro", "Não classificado; conferir UO"), money(r["despesa_fixada"]),
                        money(r["despesa_autorizada"]), money(r["despesa_realizada_pdf"]),
                        real(r["despesa_realizada_pdf"], factors[year]),
                        "Intra incluída no documento; exclusão não conciliada", int(r["pagina_pdf"]),
                        r["relatorio"], "Documental; sem harmonização com execução em fases", r["url"],
                        "Rótulos literais do RFPE008. Realizada não foi rebatizada como liquidada ou empenhada. "
                        "SUSEPE, Fundo e administração compartilhada permanecem separados; não somar ao resumo SP. "
                        "Fixada em branco não é dotação zero; verificar sucessão de UO. Real: IPCA médio anual, preços médios de2025. " + r["status_semantica"]])
    rs_document = sheet("rs_bge_documental", ["UF", "Ano", "UO", "Unidade orçamentária", "Recorte", "Despesa fixada",
                        "Despesa autorizada", "Despesa realizada (rótulo do PDF)", "Despesa realizada real 2025", "Tratamento de intra", "Página PDF",
                        "Relatório", "Cobertura", "Fonte", "Observação"], rs_rows,
                        ["Ano", "Despesa fixada", "Despesa autorizada", "Despesa realizada (rótulo do PDF)", "Despesa realizada real 2025", "Página PDF"],
                        integers=["Ano", "Página PDF"])

    rs_group_rows = []
    for r in sorted(rs_groups, key=lambda r: (int(r["ano"]), r["uo_codigo"], r["escopo_contabil"], r["gnd_codigo"])):
        rs_group_rows.append(["RS", int(r["ano"]), r["uo_codigo"], r["uo"],
                              r.get("perimetro", "Não classificado; conferir UO"),
                              GND.get(r["gnd_codigo"], r["gnd_linha"]), r["escopo_contabil"],
                              money(r["despesa_autorizada"]), money(r["despesa_realizada_pdf"]),
                              real(r["despesa_realizada_pdf"], factors[int(r["ano"])]),
                              money(r["economia_dotacao"]), int(r["pagina_pdf"]),
                              "Documental: GND; exclusão de intra só nos grupos conciliados", r["url"],
                              "RFPE022: realizada permanece rótulo documental. Escopos inclui_intra e exclui_modalidade_91 "
                              "são versões alternativas do mesmo gasto, não parcelas somáveis. Fixada sem intra não está disponível. "
                              + r["status_conciliacao_modalidades"]])
    rs_gnd_sheet = sheet("rs_gnd_documental", ["UF", "Ano", "UO", "Unidade orçamentária", "Recorte", "Grupo de despesa",
                         "Escopo contábil", "Despesa autorizada", "Despesa realizada (rótulo do PDF)", "Despesa realizada real 2025", "Economia de dotação",
                         "Página PDF", "Cobertura", "Fonte", "Observação"], rs_group_rows,
                         ["Ano", "Despesa autorizada", "Despesa realizada (rótulo do PDF)", "Despesa realizada real 2025", "Economia de dotação", "Página PDF"],
                         integers=["Ano", "Página PDF"])

    rs_csv_rows = []
    for r in sorted(rs_csv, key=lambda r: (int(r["ano"]), r["perimetro"], r["fase"], r["escopo_contabil"])):
        year = int(r["ano"])
        rs_csv_rows.append(["RS", year, r["perimetro"], r["fase"], r["escopo_contabil"],
                            money(r["valor_observado"]), money(r["valor_anual_publicavel"]),
                            real(r["valor_anual_publicavel"], factors[year]),
                            money(r["valor_positivo"]), money(r["valor_negativo"]),
                            int(r["registros"]), int(r["registros_negativos"]),
                            "12 meses auditados; não conciliado com BGE", " | ".join(sorted(rs_csv_sources[year])),
                            "Fases literais da transação no CSVv2; não substituir realizada do BGE. Pagamento não isola RAP. "
                            "Retenção é fase separada, não adicionar a pagamento. Sinais negativos preservados. "
                            "Escopos contábeis alternativos não são somáveis; classificação temática/de origem é proposta não ratificada."])
    rs_csv_sheet = sheet("rs_execucao_csv", ["UF", "Ano", "Recorte", "Fase publicada", "Escopo contábil",
                         "Valor observado", "Valor anual publicável", "Valor real 2025", "Valores positivos", "Valores negativos",
                         "Registros", "Registros negativos", "Cobertura", "Fonte", "Observação"], rs_csv_rows,
                         ["Ano", "Valor observado", "Valor anual publicável", "Valor real 2025", "Valores positivos", "Valores negativos",
                          "Registros", "Registros negativos"], integers=["Ano", "Registros", "Registros negativos"])

    mg_rows = []
    for r in sorted(mg_partial, key=lambda r: (int(r["ano"]), r["uo"], r["grupo"])):
        year = int(r["ano"])
        mg_rows.append(["MG", year, r["uo"], r["uo_nome"], "Exclusivo pelo título: proposta não ratificada",
                        GND.get(r["grupo"], r["grupo"]), money(r["vr_empenhado"]), money(r["vr_liquidado"]),
                        money(r["vr_pago"]), real(r["vr_liquidado"], factors[year]),
                        "Parcial; não é total prisional nem perímetro constante", MG_URL,
                        "Soma apenas do recorte observado. Pessoal compartilhado não foi rateado. "
                        "Pago publicado preservado sem harmonização com os pagamentos SP/RAP. " + r["limite"]])
    mg_sheet = sheet("mg_recortes_parciais", ["UF", "Ano", "UO", "Órgão", "Recorte", "Grupo de despesa",
                     "Empenhado", "Liquidado", "Pago publicado (sem harmonização)", "Liquidado real 2025",
                     "Cobertura", "Fonte", "Observação"], mg_rows,
                     ["Ano", "Empenhado", "Liquidado", "Pago publicado (sem harmonização)", "Liquidado real 2025"], integers=["Ano"])

    rap_rows = [["SP", year, SP_SCOPE, money(r["inscrito_rp_nao_processado"]),
                 money(r["pago_orcamento_mais_restos"]), None, None,
                 "Parcial: RPNP inscrito e pagamento conjunto exercício + RAP", r["source_url"],
                 "RPNP publicado; não é estoque total de obrigações. Pagamento de RAP não é isolável no campo conjunto; "
                 "não subtrair empenhado ou liquidado do pagamento conjunto para estimá-lo."]
                for year, r in sorted(sp_by_year.items())]
    sheet("rap_parcial", ["UF", "Ano", "Recorte", "Inscrito em RAP não processado", "Pago incluindo RAP",
          "Estoque total de RAP", "Pago de RAP isolado", "Cobertura", "Fonte", "Observação"], rap_rows,
          ["Ano", "Inscrito em RAP não processado", "Pago incluindo RAP", "Estoque total de RAP", "Pago de RAP isolado"], integers=["Ano"])

    context_rows = []
    for uf in UFS:
        for year in PERIOD:
            r = denominators[(uf, year)]
            pop = population.get((uf, year), {})
            context_rows.append([uf, year, money(r["total_sem_intra"]), money(r["intra_modalidade_91"]),
                                 float(factors[year]), int(pop["populacao_junho"]) if pop.get("populacao_junho") else None,
                                 "Estoque de junho; denominador escolhido do indicador10", r["fonte_url"],
                                 "DCA consolidada; deduz apenas os agregados de modalidade 91, sem somar descendentes. "
                                 "Estoque de junho disponível para o indicador10. Cálculo bloqueado exclusivamente pelo numerador corrente de custódia não segregado; não é custo contábil nem população média anual. " + pop.get("recorte", "")])
    context = sheet("contexto_estadual", ["UF", "Ano", "Liquidado estadual sem intra", "Intra estadual liquidada",
                    "Fator IPCA preços médios 2025", "População custodiada em junho", "Referência populacional", "Fonte", "Observação"],
                    context_rows, ["Ano", "Liquidado estadual sem intra", "Intra estadual liquidada", "Fator IPCA preços médios 2025", "População custodiada em junho"],
                    integers=["Ano", "População custodiada em junho"])
    context["number_formats"]["Fator IPCA preços médios 2025"] = "0.000000"

    sp_status = {
        1: ("Disponível no recorte institucional", "Dotações do órgão SAP, sem intra; FUNAP separada. Nota específica de dotação inicial em 2021 preservada no resumo."),
        2: ("Parcial: pago do exercício não isolado", "Empenhado e liquidado disponíveis; campo de pagamento inclui exercício e RAP."),
        3: ("Disponível no recorte institucional", "Liquidado dividido pela dotação atualizada do mesmo órgão, ano e exclusão de intra."),
        4: ("Disponível no recorte institucional", "GND publicados; omissões de grupos no documento não viram zeros inferidos."),
        5: ("Parcial: programas mistos", "Não separa todas as assistências, trabalho, alternativas e egressos; não há rateio."),
        6: ("Bloqueado nesta consolidação", "A composição próprios/federais/outros exige classificação anual da fonte; créditos bancários parciais não a substituem."),
        7: ("Parcial: créditos bancários identificados", "API FUNPEN parcial; não certifica total repassado, aplicado, pactuado ou saldos anuais históricos."),
        8: ("Parcial: RPNP e pago conjunto", "RPNP inscrito disponível; estoque total e pagamento de RAP isolado ausentes."),
        9: ("Disponível no recorte institucional", "IPCA médio anual e liquidado estadual DCA sem intra. Participação corresponde à SAP direta, não a toda política penal."),
        10: ("Bloqueado", "Despesa corrente anual por pessoa no estoque de junho: DespesaCorrenteCustódiaAno / PopCelaFísicaJunhoAno. Os27estoques de junho estão completos e são o denominador escolhido. Bloqueio exclusivamente pelo numerador corrente de custódia não segregado/compatível: administração inclui outros universos, alternativas ou egressos. O indicador não é custo contábil nem usa população média anual."),
    }
    rs_doc_years = {int(r["ano"]) for r in rs_doc}
    rs_csv_years = {int(r["ano"]) for r in rs_csv}
    coverage_rows = []
    for uf in UFS:
        for year in PERIOD:
            for indicator in range(1, 11):
                if uf == "SP":
                    status, note = sp_status[indicator]
                    recorte, source = SP_SCOPE, sp_by_year[year]["source_url"]
                    if indicator in (1, 2, 4, 9):
                        note += " Comparação institucional RS–SP aceita apenas para autorizada/empenhado sem intra em2017–2024; comparação integral permanece pendente."
                elif uf == "RS":
                    status = "Bloqueado: conciliação do recorte e intra pendente"
                    note = "CSV analítico não harmonizado com BGE não alimenta o resumo comparável."
                    recorte, source = "SUSEPE direta / Fundo separados, ainda sem harmonização", ""
                    if indicator == 1 and year in rs_doc_years:
                        status = "Parcial documental: fixada/autorizada do BGE"
                        note = "Ver rs_bge_documental: dotações com intra; realizada literal não equivale a fase liquidada."
                        source = " | ".join(sorted({r["url"] for r in rs_doc if int(r["ano"]) == year}))
                        if any(r["ano"] == year for r in rs_summary_evidence):
                            status = "Parcial: autorizada BGE semMA91; inicial semMA91 ausente"
                            note = "Resumo contém autorizada após conciliação integral de GND/modalidades; fixada com intra permanece só documental."
                    if indicator == 2 and year in rs_csv_years:
                        status = "Parcial: fases CSV com12meses; BGE não conciliado"
                        note = "Ver rs_execucao_csv: Empenho/Liquidação/Pagamento/Retenção literais; pagamento não isola RAP."
                        source = " | ".join(sorted(rs_csv_sources[year]))
                    if indicator == 2 and any(r["ano"] == year for r in rs_summary_evidence):
                        status = "Parcial: empenhado BGE semMA91; liquidado/pagos não harmonizados"
                        note = "Realizada é empenhada conforme volumeI; todas modalidades conciliadas. CSV literal permanece separado nas referências disponíveis."
                    if indicator == 4 and year in rs_doc_years:
                        status = "Parcial documental: GND de realizada/autorizada"
                        note = "Ver rs_gnd_documental. Fase não harmonizada; sem intra apenas nos GND de modalidades conciliadas."
                    if indicator == 9 and year in rs_doc_years:
                        status = "Parcial: empenhado BGE real2025; participação liquidada ausente"
                        note = "Resumo contém empenhado BGE semMA91 real2025 nos anos conciliados. Documental com intra conserva rótulo; não é liquidado."
                    if year in rs_doc_years:
                        bge_sources = {r["url"] for r in rs_doc if int(r["ano"]) == year}
                        if year in rs_emp_semantics:
                            bge_sources.add(rs_emp_semantics[year]["url"])
                        source = " | ".join(sorted(bge_sources | ({source} if source else set())))
                        corrections = {
                            3: ("Condicionado: liquidação do exercício não conciliada",
                                "Autorizada/empenhado BGE sem MA91 demonstrados; falta liquidação do exercício conciliada no mesmo recorte. Não calcular execução liquidado/dotação a partir de empenho."),
                            4: ("Disponível no recorte: composição do empenhado BGE sem MA91",
                                "Todos os GND e modalidades da SUSEPE conciliam em2017–2024; composição do empenhado e da autorizada viável sem MA91. Não rotular como composição do liquidado."),
                            5: ("Condicionado: classificação temática não ratificada",
                                "Há ações/projetos e programas observados, mas a classificação em custódia, assistências, trabalho, alternativas e egressos não foi ratificada; itens mistos não recebem rateio."),
                            6: ("Condicionado: origem de financiamento não ratificada",
                                "Classificação de recurso/fonte exige correspondência anual validada. Créditos MJSP parciais não substituem a composição próprios/federais/outros da despesa."),
                            8: ("Parcial: RAP não isolado nas fases observadas",
                                "O BGE fornece empenho; o CSV registra liquidação/pagamento pela data da transação, sem isolar RAP do exercício. Não há série conciliada de estoques, inscrições e pagamentos de RAP do recorte."),
                            9: ("Parcial: evolução do empenhado real viável; participação liquidada nula",
                                "Empenhado BGE SUSEPE sem MA91 e sua evolução a preços médios de2025 disponíveis em2017–2024. Participação no gasto estadual na fase liquidada permanece nula; não trocar o denominador de fase."),
                        }
                        if indicator in corrections:
                            status, note = corrections[indicator]
                    elif indicator not in (7, 10):
                        status = "Ausente neste lote: BGE2025 não íntegro"
                        note = "O lote documental íntegro cobre2017–2024. Não há valor BGE2025 aceito nesta integração; ausência não equivale a zero."
                        source = "https://cage.fazenda.rs.gov.br/prestacao-de-contas-do-governador"
                else:
                    evidence = mg_coverage.get(indicator, {})
                    status = "Condicionado: total prisional não delimitado"
                    if evidence.get("status", "").startswith("nao_suficiente"):
                        status = "Insuficiente no detalhe disponível"
                    note = evidence.get("fundamento", "Recortes por título propostos, não ratificados; pessoal compartilhado sem rateio.")
                    if indicator == 9:
                        note = "IPCA e denominador DCA já disponíveis; falta total prisional completo com pessoal seguramente segregado."
                    if indicator in (1, 3) and year <= 2019:
                        status = "Ausente nesta coleta: dotação estruturada2017–2019"
                        note = "Execução disponível; dotação estruturada observada só2020–2025. LOA documental não substitui série estruturada não coletada."
                    if indicator == 8:
                        status = "Condicionado: RAP com ação" if year <= 2020 else "Parcial: histórico RAP sem ação"
                        note = ("Fonte histórica2017–2020 contém ação/função/subfunção/programa; equivalência de RAP e recorte ainda não homologados."
                                if year <= 2020 else "Fonte histórica2021–2025 sem ação/função/subfunção/programa; só UO e outras dimensões. SIAFI2025 é complemento separado.")
                    recorte, source = "Recortes exclusivos pelo título (proposta parcial)", MG_URL
                if indicator == 7:
                    status, note = sp_status[7]
                    record = next((r for r in funding if r["uf"] == uf and int(r["ano"]) == year), {})
                    if not record.get("creditos_mjsp_identificados"):
                        status = "Sem crédito identificado na amostra; cobertura incompleta"
                    note += " Convênios tradicionais não foram conciliados nesta coleta."
                    source = "https://api-publica.transferegov.gestao.gov.br/fundoafundo/docs"
                if indicator == 10:
                    status, note = sp_status[10]
                coverage_rows.append([uf, year, indicator, INDICATORS[indicator], recorte, status, source, note])
    coverage = sheet("cobertura", ["UF", "Ano", "Indicador", "Indicador descrito", "Recorte", "Situação", "Fonte", "Observação"],
                     coverage_rows, ["Ano", "Indicador"], integers=["Ano", "Indicador"])

    errors, checks = [], []

    def check(label, ok, detail=None):
        checks.append({"teste": label, "resultado": "PASS" if ok else "FAIL", "detalhe": detail})
        if not ok:
            errors.append(label)

    for s in sheets:
        check(s["name"] + ": dimensões e cabeçalhos", len(set(s["headers"])) == len(s["headers"])
              and all(len(r) == len(s["headers"]) for r in s["rows"]))
        numeric_indices = [s["headers"].index(h) for h in s["numeric_columns"]]
        check(s["name"] + ": números tipados e finitos", all(
            r[i] is None or (isinstance(r[i], (int, float)) and not isinstance(r[i], bool) and math.isfinite(r[i]))
            for r in s["rows"] for i in numeric_indices))
    def unique(s, fields):
        indices = [s["headers"].index(h) for h in fields]
        keys = [tuple(r[i] for i in indices) for r in s["rows"]]
        check(s["name"] + ": chaves únicas", len(keys) == len(set(keys)), fields)
    unique(summary, ["UF", "Ano", "Recorte"])
    unique(composition, ["UF", "Ano", "Recorte", "Grupo de despesa"])
    unique(priorities, ["UF", "Ano", "Recorte", "Programa"])
    unique(financing, ["UF", "Ano"])
    unique(rs_document, ["UF", "Ano", "UO"])
    unique(rs_gnd_sheet, ["UF", "Ano", "UO", "Grupo de despesa", "Escopo contábil"])
    unique(rs_csv_sheet, ["UF", "Ano", "Recorte", "Fase publicada", "Escopo contábil"])
    unique(mg_sheet, ["UF", "Ano", "UO", "Grupo de despesa"])
    unique(context, ["UF", "Ano"])
    unique(coverage, ["UF", "Ano", "Indicador"])
    check("IPCA: nove anos completos", set(factors) == set(PERIOD) and factors[2025] == 1)
    check("DCA: 81 linhas e 27 denominadores únicos", len(dca) == 81 and len(denominators) == 27)
    check("DCA: 81 identidades total menos intra", all(dec(r["total_inclui_intra"]) - dec(r["intra_modalidade_91"]) == dec(r["total_sem_intra"]) for r in dca))
    check("SP: nove anos completos", set(sp_by_year) == set(PERIOD) and len(totals) == 9)
    check("Resumo: MG ausente e RS limitado a autorizada/empenhado semMA91", all(
        r[0] == "SP" or r[0] == "RS" and all(r[i] is None for i in (3, 6, 7, 8, 9, 10, 11, 12, 13)) for r in summary_rows))
    check("RS: oito anos de semântica e escopo completo no resumo", {r["ano"] for r in rs_summary_evidence} == set(range(2017, 2025)))
    sums = defaultdict(Decimal)
    for r in groups:
        sums[int(r["ano"])] += dec(r["liquidado"])
    check("SP: grupos conciliam liquidado anual", all(sums[y] == dec(r["liquidado"]) for y, r in sp_by_year.items()))
    program_sums = defaultdict(Decimal)
    for r in programs:
        program_sums[int(r["ano"])] += dec(r["liquidado"])
    check("SP: programas sem PPA conciliam liquidado anual", all(program_sums[y] == dec(r["liquidado"]) for y, r in sp_by_year.items()))
    check("Financiamento: 27 linhas e ausências preservadas", len(funding_rows) == 27 and all(
        (r[3] is None) == (src["creditos_mjsp_identificados"] == "")
        for r, src in zip(funding_rows, sorted(funding, key=lambda r: (UFS.index(r["uf"]), int(r["ano"]))))))
    check("Cobertura: 270 células de indicador", len(coverage_rows) == 270)
    check("Indicador 10 bloqueado nas 27 UF/ano", sum(r[2] == 10 and r[5] == "Bloqueado" for r in coverage_rows) == 27)
    check("Realização RS preserva rótulo documental", "Liquidado" not in rs_document["headers"] and "Empenhado" not in rs_document["headers"])
    check("RS: só PDFs íntegros declarados no manifesto documental", all(
        (int(r["ano"]), r["url"]) in rs_valid_documents for r in rs_doc + rs_groups))
    rs_group_sums = defaultdict(Decimal)
    for r in rs_groups:
        if r["escopo_contabil"] == "inclui_intra":
            rs_group_sums[(int(r["ano"]), r["uo_codigo"])] += dec(r["despesa_realizada_pdf"])
    check("RS: GND com intra concilia realizada documental por UO", all(
        rs_group_sums[(int(r["ano"]), r["uo_codigo"])] == dec(r["despesa_realizada_pdf"])
        for r in rs_doc if (int(r["ano"]), r["uo_codigo"]) in rs_group_sums))
    check("RS CSV: somente v2 com12meses e aritmética validada", not rs_csv_rows or rs_csv_valid
          and all(rs_csv_status["anos"][str(r[1])] == "completo_12_meses" for r in rs_csv_rows))
    check("Dotações SP sem intra em todas as fontes", all(r["intraorcamentarias"] == "excluidas" for r in totals))
    check("Preço real: multiplicação pela média anual IPCA", all(
        row[12] == real(sp_by_year[row[1]]["liquidado"], factors[row[1]]) for row in summary_rows if row[0] == "SP"))
    check("Empenhado real: preço médio2025 nas duas UFs", all(row[17] == real(row[5], factors[row[1]]) for row in summary_rows))
    check("Execução e participação: divisores do mesmo ano", all(
        row[9] == ratio(sp_by_year[row[1]]["liquidado"], sp_by_year[row[1]]["dotacao_atualizada"])
        and row[13] == ratio(sp_by_year[row[1]]["liquidado"], denominators[("SP", row[1])]["total_sem_intra"])
        for row in summary_rows if row[0] == "SP"))

    now = datetime.now(timezone.utc).isoformat()
    payload = {"sheets": sheets, "metadata": {
        "gerado_em_utc": now, "periodo_alvo": PERIOD, "uso": "Cópia exploratória de teste; sem adoção canônica",
        "precos_reais": "IPCA, média dos índices mensais de cada ano; preços médios de 2025",
        "regra_ausencias": "Ausente = null; zeros apenas quando publicados/coletados como zero",
        "resumo_harmonizado": "SP/SAP direta2017–25 e RS/SUSEPE2017–24 semMA91: comparação limitada a autorizada/empenhado; inicial/liquidado/pagos RS ausentes",
        "rs_resumo_evidencia": rs_summary_evidence,
        "rs_analitico_incluido": bool(rs_csv_rows), "rs_analitico_comparavel_com_bge": False,
        "rs_analitico_anos": sorted(rs_csv_years), "rs_documental_anos": sorted(rs_doc_years),
        "rs_documental_incluido": bool(rs_rows),
        "rs_controles_excluidos_por_integridade_nao_demonstrada": len(rs_doc_all) - len(rs_doc),
        "mg_total_integral_incluido": False, "classificacao_mg_ratificada": False,
        "indicador_10_calculado": False,
        "indicador_10_definicao": "Despesa corrente anual por pessoa no estoque de junho",
        "indicador_10_formula": "DespesaCorrenteCustódiaAno / PopCelaFísicaJunhoAno",
        "indicador_10_bloqueio": "Numerador corrente de custódia não segregado/compatível; os27estoques de junho estão completos",
        "pagamentos": "SP publica exercício+RAP conjuntamente; MG permanece em recorte separado sem harmonização",
        "financiamento": "Créditos bancários MJSP identificados em contas FUNPEN parciais; não são total de repasses ou aplicações",
        "restricoes": ["Não somar abas que descrevem o mesmo gasto em níveis distintos",
                       "Não somar FUNAP ao SAP por mera vinculação institucional",
                       "Não somar transferências recebidas à despesa estadual",
                       "Não atribuir saldos/planos atuais ao ano de coorte",
                       "Não interpretar população de junho como média anual",
                       "Não comparar fixada/autorizada/realizada RS com fases SP sem conciliação"],
        "entradas": used, "script_sha256": digest(Path(__file__)),
        "validacao": {"resultado": "PASS" if not errors else "FAIL", "testes": len(checks), "falhas": errors},
    }}
    for s in sheets:
        with (out / (s["name"] + ".csv")).open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(s["headers"])
            writer.writerows(s["rows"])
    (out / "dados_workbook.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    validation = {"gerado_em_utc": now, "resultado": "PASS" if not errors else "FAIL", "testes": checks,
                  "linhas_por_aba": {s["name"]: len(s["rows"]) for s in sheets}, "entradas": used,
                  "dados_workbook_sha256": digest(out / "dados_workbook.json")}
    (out / "validacao_painel.json").write_text(json.dumps(validation, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"resultado": validation["resultado"], "linhas_por_aba": validation["linhas_por_aba"],
                      "testes": len(checks), "falhas": errors}, ensure_ascii=False))
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[3])
    consolidate(parser.parse_args().repo.resolve())
