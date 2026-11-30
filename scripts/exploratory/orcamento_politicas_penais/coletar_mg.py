"""Coleta exploratoria auditavel do orcamento penal de MG (sem rateios presumidos).

Usa somente biblioteca-padrao. Arquivos oficiais permanecem em outputs/temp;
somente agregados compactos e proveniencia sao entregues em outputs/tabelas.
Por padrao coleta2017-2025. Execute --inspect para inspecionar esquemas,
ou --years 2017 2019 2023 2025 para repetir somente os quatro anos de prova.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CACHE = ROOT / "outputs/temp/orcamento_politicas_penais/mg"
OUT = ROOT / "outputs/tabelas/orcamento_politicas_penais_2017_2025/mg"
API = "https://dados.mg.gov.br/api/3/action/"
MANIFEST: dict[str, dict] = {}
EXERCISES = set(range(2017, 2026))
KEY_FIELDS = ["ano", "uo", "uo_nome", "funcao", "subfuncao", "programa", "acao", "acao_nome",
              "grupo", "modalidade", "fonte", "fonte_nome", "ipu", "recorte", "prioridade"]
# PRIISIONAL e grafia literal da acao4221 de2017; manter o titulo original.
EXCLUSIVE_TERMS = ("prision", "priision", "preso", "penitenci", "custodia", "monitoramento eletronico")


def cents(value):
    value = str(value or "0").strip()
    negative = value.startswith("-")
    value = value.lstrip("+-")
    if "e" in value.lower():
        from decimal import Decimal
        return int(Decimal(("-" if negative else "") + value) * 100)
    whole, _, fraction = value.partition(".")
    if len(fraction) > 2 and any(c != "0" for c in fraction[2:]):
        raise ValueError(f"Valor monetario tem mais de duas casas: {value}")
    result = int(whole or "0") * 100 + int((fraction + "00")[:2])
    return -result if negative else result


def money(value):
    sign = "-" if value < 0 else ""
    value = abs(value)
    return f"{sign}{value // 100}.{value % 100:02d}"


def classify(name, uo, year):
    """Triagem textual revisavel; nao transforma classificacao em total integral."""
    n = norm(name)
    prison = any(term in n for term in EXCLUSIVE_TERMS)
    mixed = "socioeduc" in n or "seguranca publica" in n or "coronavirus" in n or "covid" in n
    if prison and not mixed:
        if "saude" in n:
            priority = "saude_prisional"
        elif "monitoramento eletronico" in n:
            priority = "monitoramento_eletronico"
        elif "custodias alternativas" in n:
            priority = "custodias_alternativas_APAC_conferir_objeto"
        elif "modernizacao" in n or "expansao" in n or "reaparelhamento" in n:
            priority = "infraestrutura_e_equipamentos"
        elif "custodia" in n:
            priority = "custodia_e_ressocializacao_agregadas"
        else:
            priority = "outro_penal_identificado_no_titulo"
        return "exclusivo_pelo_titulo_proposta", priority
    if prison and mixed:
        return "compartilhado_explicito", "prisional_e_outros_publicos"
    if uo in {"1451", "1691", "4141"}:
        if "socioeduc" in n or "adolescente" in n:
            return "fora_recorte_prisional_explicito", "socioeducativo"
        if "pessoal" in n or "administracao" in n or "assessoramento" in n or "apoio" in n:
            return "sem_atribuicao_prisional_segura", "pessoal_ou_administracao_compartilhada"
        return "sem_atribuicao_prisional_segura", "outras_politicas_ou_gestao"
    return "somente_subfuncao_421_nao_delimitado", "nao_delimitado"


def load_dimensions(pkg):
    resources = resource_map(pkg)
    result = {}
    for name in ("dm_acao", "dm_unidade_orc", "dm_grupo_desp", "dm_fonte", "dm_programa",
                 "dm_procedencia", "dm_subfuncao_desp", "dm_funcao_desp", "dm_modalidade_aplic"):
        if name not in resources:
            continue
        data = list(rows(resource_file(pkg, resources[name])))
        if not data:
            raise ValueError(f"Dimensao vazia: {name}")
        idfield = next(k for k in data[0] if k.startswith("id_"))
        index = {}
        for record in data:
            key = record[idfield]
            if key in index and index[key] != record:
                raise ValueError(f"Dimensao {name}, chave conflitante: {key}")
            index[key] = record
        result[name] = index
    return result


def get_dim(dims, dimension, key):
    return dims.get(dimension, {}).get(str(key), {})


def legacy_key(row, dims, year):
    uo = get_dim(dims, "dm_unidade_orc", row["id_unidade_orc"])
    ac = get_dim(dims, "dm_acao", row.get("id_acao"))
    source = get_dim(dims, "dm_fonte", row.get("id_fonte"))
    unit = uo.get("cd_unidade_orc", row.get("cd_unidade_orc", ""))
    name = ac.get("nome", "")
    tag, priority = classify(name, unit, year)
    values = {
        "ano": year, "uo": unit, "uo_nome": uo.get("nome", ""),
        "funcao": get_dim(dims, "dm_funcao_desp", row.get("id_funcao")).get("cd_funcao", ""),
        "subfuncao": get_dim(dims, "dm_subfuncao_desp", row.get("id_subfuncao")).get("cd_subfuncao", ""),
        "programa": get_dim(dims, "dm_programa", row.get("id_programa")).get("cd_programa", ""),
        "acao": ac.get("cd_acao", ""), "acao_nome": name,
        "grupo": get_dim(dims, "dm_grupo_desp", row.get("id_grupo")).get("cd_grupo", ""),
        "modalidade": get_dim(dims, "dm_modalidade_aplic", row.get("id_modalidade_aplic", row.get("id_modalidade"))).get("cd_modalidade_aplic", ""),
        "fonte": source.get("cd_fonte", ""), "fonte_nome": source.get("nome", ""),
        "ipu": get_dim(dims, "dm_procedencia", row.get("id_procedencia")).get("cd_procedencia", ""),
        "recorte": tag, "prioridade": priority,
    }
    return tuple(values[k] for k in KEY_FIELDS)


def selected_ids(dims):
    units = {k for k, r in dims["dm_unidade_orc"].items() if r["cd_unidade_orc"] in {"1451", "1691", "4141"}}
    actions = {k for k, r in dims["dm_acao"].items() if any(term in norm(r["nome"]) for term in EXCLUSIVE_TERMS)}
    subfunctions = {k for k, r in dims.get("dm_subfuncao_desp", {}).items() if r.get("cd_subfuncao") == "421"}
    return units, actions, subfunctions


def selected(row, ids):
    return row.get("id_unidade_orc") in ids[0] or row.get("id_acao") in ids[1] or row.get("id_subfuncao") in ids[2]


def aggregates_to_rows(aggregate, measures, source):
    result = []
    for key, values in sorted(aggregate.items()):
        record = dict(zip(KEY_FIELDS, key))
        record["fonte_coleta"] = source
        record.update({m: money(values[i]) for i, m in enumerate(measures)})
        result.append(record)
    return result


def collect_legacy(pkg, dims, years):
    result, coverage, denominators, staffing = [], [], [], []
    resources = resource_map(pkg)
    ids = selected_ids(dims)
    measures = ["vr_empenhado", "vr_liquidado", "vr_pago"]
    for year in years:
        name = f"ft_despesa_{year}"
        if name not in resources:
            coverage.append({"ano": year, "conjunto": "despesa", "status": "recurso_ausente"})
            continue
        print(f"MG despesa {year}: baixando e agregando", flush=True)
        try:
            path = resource_file(pkg, resources[name])
        except (OSError, urllib.error.URLError) as error:
            coverage.append({"ano": year, "conjunto": "despesa", "status": "falha_download_sem_imputacao",
                             "url": resources[name]["url"], "erro": str(error)})
            print(f"MG {year}: arquivo indisponivel; {error}; ano nao imputado", flush=True)
            write_csv("cobertura_execucao.csv", coverage)
            continue
        aggregate = defaultdict(lambda: [0, 0, 0])
        staff_aggregate = defaultdict(lambda: [0, 0, 0])
        empenho_lookup = {}
        empenho_status = "recurso_ausente"
        empenho_name = f"dm_empenho_desp_{year}"
        if empenho_name in resources:
            try:
                for record in rows(resource_file(pkg, resources[empenho_name])):
                    if record.get("unidade_executora", "").startswith(("145", "169", "414")):
                        empenho_lookup[record["id_empenho"]] = record
                empenho_status = "arquivo_integral_lido"
            except (OSError, urllib.error.URLError) as error:
                empenho_status = "falha_download_sem_imputacao: " + str(error)
        state = [0, 0, 0]
        count = kept = 0
        months = set()
        missing = set()
        key_cache = {}
        dimension_fields = ["id_unidade_orc", "id_funcao", "id_subfuncao", "id_programa", "id_acao", "id_grupo", "id_modalidade_aplic", "id_fonte", "id_procedencia"]
        for row in rows(path):
            count += 1
            if int(row["ano_particao"]) != year:
                raise ValueError(f"Particao inesperada em {name}: {row['ano_particao']}")
            months.add(row.get("dt_anomes", ""))
            values = [cents(row[m]) for m in measures]
            for i, value in enumerate(values):
                state[i] += value
            if not selected(row, ids):
                continue
            kept += 1
            cache_key = tuple(row.get(f, "") for f in dimension_fields)
            if cache_key not in key_cache:
                key_cache[cache_key] = legacy_key(row, dims, year)
            key = key_cache[cache_key]
            if not key[1] or not key[7]:
                missing.add(cache_key)
            for i, value in enumerate(values):
                aggregate[key][i] += value
            if key[1] in {"1451", "1691"} and (key[8] == "1" or "pessoal" in norm(key[7])):
                emp = empenho_lookup.get(row.get("id_empenho"), {})
                skey = key + (emp.get("unidade_executora", ""), emp.get("cd_uni_prog_gasto", ""), emp.get("uni_prog_gasto", ""))
                for i, value in enumerate(values):
                    staff_aggregate[skey][i] += value
        result.extend(aggregates_to_rows(aggregate, measures, "CGE_Despesa"))
        for key, values in sorted(staff_aggregate.items()):
            record = dict(zip(KEY_FIELDS + ["UE_descricao_fonte", "UPG_codigo", "UPG_descricao_fonte"], key))
            record.update({m: money(values[i]) for i, m in enumerate(measures)})
            record["tratamento"] = "parcela_observada_por_lotacao_orcamentaria_sem_rateio; rotulo_nao_prova_total_integral"
            staffing.append(record)
        coverage.append({"ano": year, "conjunto": "despesa", "status": "arquivo_integral_lido", "linhas_lidas": count,
                         "linhas_selecionadas": kept, "meses": "|".join(sorted(months)), "chaves_sem_dimensao": len(missing),
                         "dimensao_empenho_status": empenho_status,
                         "arquivo": str(path.relative_to(ROOT)).replace("\\", "/")})
        denominators.append({"ano": year, "perimetro": "estado_publicado_inclui_poderes_e_intra_sem_ajuste",
                             **{m: money(state[i]) for i, m in enumerate(measures)}})
        print(f"MG {year}: {count} registros; {kept} selecionados; {len(aggregate)} agregados", flush=True)
        write_csv("execucao_por_acao.csv", result)
        write_csv("cobertura_execucao.csv", coverage)
        write_csv("denominadores_estaduais_nao_harmonizados.csv", denominators)
        write_csv("pessoal_por_UE_UPG_historico.csv", staffing)
        write_json("fontes.json", list(MANIFEST.values()))
    return result, coverage


def collect_credit(pkg, dims, years):
    resource = resource_map(pkg)["ft_orcamento_cred_alt"]
    path = resource_file(pkg, resource)
    measures = ["vr_credito_inicial", "vr_credito_autorizado", "vr_credito_suplem", "vr_credito_extraord", "vr_credito_especial", "vr_anulacao_credito"]
    aggregate = defaultdict(lambda: [0] * len(measures))
    coverage = defaultdict(lambda: {"linhas_lidas": 0, "linhas_selecionadas": 0})
    ids = selected_ids(dims)
    unit_samples = defaultdict(set)
    for row in rows(path):
        year = int(row["ano_particao"])
        if year not in years:
            continue
        coverage[year]["linhas_lidas"] += 1
        if not selected(row, ids):
            continue
        coverage[year]["linhas_selecionadas"] += 1
        key = legacy_key(row, dims, year)
        if row.get("cd_unidade_orc") and key[1] != row["cd_unidade_orc"]:
            raise ValueError("Codigo UO diverge entre fato de credito e dimensao")
        for i, m in enumerate(measures):
            aggregate[key][i] += cents(row[m])
        if key[1] == "1451" and key[6] == "2417":
            unit_samples[year].add(row.get("sqa_unidade_exec", ""))
    data = aggregates_to_rows(aggregate, measures, "CGE_Credito_Alteracao")
    write_csv("credito_por_acao.csv", data)
    write_csv("cobertura_credito.csv", [{"ano": y, "status": "movimentos_arquivo_integral_lidos" if y in coverage else "ano_ausente_no_arquivo_publicado",
              "sqa_unidade_exec_2417_sem_dicionario": "|".join(sorted(unit_samples[y])), **coverage[y]} for y in sorted(years)])
    return data


def code_indexes(dims):
    result = {}
    for dimension, data in dims.items():
        index = {}
        for record in data.values():
            codefield = next((k for k in record if k.startswith("cd_")), None)
            if codefield:
                index[(record.get("ano_exercicio", ""), record[codefield])] = record
        result[dimension] = index
    return result


def modern_key(row, indexes):
    year = str(row["ano"])
    def lookup(dimension, code):
        return indexes.get(dimension, {}).get((year, code), indexes.get(dimension, {}).get(("", code), {}))
    unit, action = row["uo_cod"], row.get("acao_cod", "")
    uo = lookup("dm_unidade_orc", unit)
    ac = lookup("dm_acao", action)
    source = lookup("dm_fonte", row.get("fonte_cod", ""))
    tag, priority = classify(ac.get("nome", ""), unit, int(year))
    return (int(year), unit, uo.get("nome", ""), row.get("funcao_cod", ""), row.get("subfuncao_cod", ""),
            row.get("programa_cod", ""), action, ac.get("nome", ""), row.get("grupo_cod", ""),
            row.get("modalidade_cod", ""), row.get("fonte_cod", ""), source.get("nome", ""),
            row.get("ipu_cod", ""), tag, priority)


def collect_modern(dims):
    pkg = package("dados-armazem-siafi-2025")
    resources = resource_map(pkg)
    indexes = code_indexes(dims)
    profiles, coverage = [], []
    for resource_name in ("credito", "execucao", "restos_pagar", "restos_pagar_folha"):
        print(f"MG SIAFI2025 {resource_name}: baixando e agregando", flush=True)
        path = resource_file(pkg, resources[resource_name])
        aggregate = defaultdict(lambda: defaultdict(int))
        count = kept = 0
        months = set()
        for row in rows(path):
            count += 1
            if row["uo_cod"] not in {"1451", "1691", "4141"}:
                continue
            kept += 1
            key_base = modern_key(row, indexes)
            month = row.get("mes_cod", "")
            months.add(month)
            extra = (month, row.get("ue_cod", ""), row.get("upg_cod", ""), row.get("uo_fin_cod", ""),
                     row.get("ano_rp", row.get("ano_rp_folha", "")))
            key = key_base + extra
            for field, value in row.items():
                if field.startswith("vlr_"):
                    aggregate[key][field] += cents(value)
        output = []
        for key, vals in sorted(aggregate.items()):
            record = dict(zip(KEY_FIELDS + ["mes", "ue", "upg", "uo_financiadora", "ano_origem_rap"], key))
            record.update({field: money(value) for field, value in vals.items()})
            record["escopo_UE_UPG"] = "codigos_observados_sem_dicionario_funcional_validado"
            output.append(record)
        write_csv(f"siafi_2025_{resource_name}_agregado.csv", output)
        if resource_name == "execucao":
            staff = [r for r in output if r["acao"] == "2417" and r["uo"] == "1451"]
            write_csv("pessoal_2417_UE_UPG_2025.csv", staff)
        coverage.append({"ano": 2025, "conjunto": "SIAFI_" + resource_name, "status": "arquivo_integral_lido",
                         "linhas_lidas": count, "linhas_selecionadas": kept, "agregados": len(output),
                         "meses_observados": "|".join(sorted(months)),
                         "nota": "RAP: saldos e inscricoes preservados por mes; nao somar estoques de meses diferentes" if "restos" in resource_name else ""})
    write_csv("cobertura_siafi_2025.csv", coverage)
    return coverage


def enrich_staff(years):
    pkg = package("despesa")
    resources = resource_map(pkg)
    labels = defaultdict(set)
    dimensions = []
    for year in years:
        resource = resources[f"dm_empenho_desp_{year}"]
        try:
            path = resource_file(pkg, resource)
        except (OSError, urllib.error.URLError) as error:
            print(f"MG dimensao de empenho {year}: indisponivel ({error}); sem imputacao", flush=True)
            continue
        for row in rows(path):
            unit = row.get("unidade_executora", "")
            if not unit.startswith(("145", "169", "414")):
                continue
            ue = unit.partition(" - ")[0]
            code = row.get("cd_uni_prog_gasto", "")
            desc = row.get("uni_prog_gasto", "")
            labels[(year, ue, code)].add((unit, desc))
        print(f"MG dimensao de empenho {year}: rotulos UE/UPG observados", flush=True)
    for (year, ue, upg), descriptions in sorted(labels.items()):
        for unit, desc in sorted(descriptions):
            dimensions.append({"ano": year, "UE_codigo": ue, "UE_descricao_fonte": unit, "UPG_codigo": upg,
                               "UPG_descricao_fonte": desc, "nota": "rotulo observado na dimensao anual de empenho; nao e cadastro normativo de vigencia"})
    write_csv("dimensao_UE_UPG_observada.csv", dimensions)
    path = OUT / "pessoal_2417_UE_UPG_2025.csv"
    if path.exists():
        enriched = []
        for row in rows(path):
            observed = labels.get((2025, row["ue"], row["upg"]), set())
            names = sorted({desc for _, desc in observed if desc})
            row["UE_descricao_observada"] = " | ".join(sorted({unit for unit, _ in observed}))
            row["UPG_descricao_observada"] = " | ".join(names)
            n = norm(" ".join(names))
            if "suapi" in n:
                tag = "parcela_rotulada_SUAPI_sem_atribuir_administracao_comum"
            elif "socio educativ" in n:
                tag = "parcela_rotulada_socioeducativo"
            else:
                tag = "parcela_sem_atribuicao_prisional_segura"
            row["evidencia_atribuicao"] = tag
            enriched.append(row)
        write_csv("pessoal_2417_UE_UPG_2025_com_rotulos.csv", enriched)
    write_json("fontes_dimensoes_empenho.json", list(MANIFEST.values()))


def collect_rap(years):
    pkg = package("restos_pagar")
    resources = resource_map(pkg)
    schema = schema_for(pkg)
    dims = load_dimensions(pkg)
    # O catalogo de RAP denomina as dimensoes historicas com sufixo _resto.
    for name in ("dm_acao_resto", "dm_funcao_resto", "dm_subfuncao_resto", "dm_programa_resto"):
        if name in resources:
            records = list(rows(resource_file(pkg, resources[name])))
            idfield = next(k for k in records[0] if k.startswith("id_"))
            alias = name.replace("_resto", "")
            if alias == "dm_funcao": alias = "dm_funcao_desp"
            if alias == "dm_subfuncao": alias = "dm_subfuncao_desp"
            dims[alias] = {r[idfield]: r for r in records}
    ids = selected_ids(dims)
    aggregate = defaultdict(lambda: defaultdict(int))
    coverage = []
    for year in years:
        name = f"ft_restos_pagar_{year}"
        if name not in resources:
            continue
        print(f"MG RAP {year}: baixando e agregando", flush=True)
        path = resource_file(pkg, resources[name])
        n = kept = 0
        has_action = None
        for row in rows(path):
            n += 1
            if has_action is None: has_action = "id_acao" in row
            if not selected(row, ids): continue
            kept += 1
            key = legacy_key(row, dims, year) + (row.get("ano_origem", row.get("ano_empenho", "")),)
            for field, value in row.items():
                if field.startswith("vr_"):
                    aggregate[key][field] += cents(value)
        coverage.append({"ano": year, "status": "arquivo_integral_lido_sem_equivalencia_RAP_homologada",
                         "linhas_lidas": n, "linhas_selecionadas": kept,
                         "classificacao_funcional_programatica_no_arquivo": has_action,
                         "limite": "acao/funcao/subfuncao/programa ausentes na fonte; preservado somente orgao" if not has_action else ""})
    output = []
    for key, vals in sorted(aggregate.items()):
        record = dict(zip(KEY_FIELDS + ["ano_origem_rap"], key))
        record.update({field: money(value) for field, value in vals.items()})
        output.append(record)
    write_csv("rap_historico_por_acao.csv", output)
    write_csv("cobertura_rap.csv", coverage)
    fields = [{"recurso": r.get("name"), "campos": [f["name"] for f in r.get("schema", {}).get("fields", [])]}
              for r in schema.get("resources", []) if r.get("name") in {f"ft_restos_pagar_{y}" for y in years}]
    write_json("esquemas_rap.json", fields)
    return coverage


def report_viability(years, exec_coverage, credit):
    statuses = [
        (1, "condicionado", "Creditos reais por acao/fonte coletados somente em2020-2025; 2017-2019 ausentes no arquivo estruturado. Pessoal2417 sem atribuicao prisional segura e identificadores internos sem dicionario funcional."),
        (2, "condicionado", "Empenhado/liquidado/pago observados; total prisional completo depende da segregacao do pessoal e da administracao compartilhados."),
        (3, "condicionado", "Calculo possivel para recortes coincidentes em2020-2025; falta dotacao estruturada2017-2019. Conciliar movimentos de credito e nao atribuir dotacao2417 integral ao prisional."),
        (4, "condicionado", "Grupos economicos observados. Composicao do gasto prisional completo nao demonstrada por falta de segregacao do pessoal."),
        (5, "nao_suficiente_no_detalhe_proposto", "Titulos separam saude, infraestrutura e monitoramento; custodia/ressocializacao e prevencao nao separam todas assistencias, trabalho e egressos."),
        (6, "condicionado", "Fonte e IPU observados; classificacao federal/proprio/outros exige ementarios anuais e matriz de correspondencias vigente."),
        (7, "nao_suficiente_nesta_coleta", "Campos de instrumentos existem em2025; nao houve conciliacao pactuado/recebido/aplicado/saldo nem extratos de conta."),
        (8, "condicionado", "RAP preservado como recorte proprio; arquivos historicos recentes sem acao/funcao/subfuncao/programa impedem segregar politicas dentro da UO. Reconciliar folha, processados/nao processados, ano de origem e estoques."),
        (9, "condicionado", "Denominador estadual publicado nao harmonizado; falta deflator e total prisional completo com pessoal seguramente segregado."),
        (10, "nao_suficiente_nesta_coleta", "Faltam pessoal prisional segregado e populacao media com mesmo universo de custodia; nao publicar custo por preso."),
    ]
    write_csv("matriz_viabilidade_10_indicadores.csv", [{"uf": "MG", "indicador_id": i, "periodo_alvo": "2017-2025",
                "status": status, "fundamento": text} for i, status, text in statuses])
    write_json("limites_e_metodo.json", {
        "periodo_alvo": [2017, 2025], "anos_execucao_solicitados": years,
        "anos_execucao_integralmente_lidos": [r["ano"] for r in exec_coverage if r["status"] == "arquivo_integral_lido"],
        "falhas_execucao": [r for r in exec_coverage if r["status"] != "arquivo_integral_lido"],
        "anos_dotacao_observados": sorted({int(r["ano"]) for r in credit}),
        "recortes_sao_proposta_exploratoria_nao_ratificada": True,
        "total_integral_prisional_calculado": False,
        "dotacao_estruturada_observada": "2020-2025; nao foi inferida cobertura2017-2019 pela existencia de LOA documental",
        "recorte": "Todos os registros das UO1451/1691/4141, alem de subfuncao421 e titulos penais em outros orgaos. Classificacao textual explicita e revisavel.",
        "valores": "Reais nominais; soma em centavos inteiros; valores negativos/anulacoes preservados; nenhuma imputacao ou rateio.",
        "compartilhados": "Nao somar com exclusivo para denominar total prisional. UO1451 muda de escopo com fusao SEAP/SESP em2019.",
        "comparabilidade": "Exclusivo pelo titulo e uma proposta anual, nao um perimetro constante entre anos/UF. A saude prisional2017 tem pessoal explicitado na acao4221; pessoal generico de outros anos nao foi apropriado por analogia.",
        "RAP": "Tabelas separadas da execucao do exercicio. Saldos/inscricoes2025 preservados por mes; sem somar estoques entre meses.",
        "perimetros_fontes": "Despesa historica inclui UO1451/1691/4141, qualquer subfuncao421 e titulos penais externos. SIAFI2025 restringe UO1451/1691/4141; comparacao entre fontes apenas na intersecao das UO.",
        "pessoal": "2417 permanece sem atribuicao prisional integral segura. Dimensao de empenho identifica rotulos UE/UPG; grande parcela UPG0 nao rotulada. Folha nominal nao substitui execucao.",
        "fontes_documentais": [
            {"url": "https://mediaserver.almg.gov.br/acervo/405/302/2405302.pdf", "localizacao": "QDD2025 pp167,169-173", "uso": "pessoal compartilhado; saude10.421; FPE inclui socioeducativo"},
            {"url": "https://www.almg.gov.br/legislacao-mineira/texto/LEI/23304/2019/", "localizacao": "art65", "uso": "sucessao SEAP/SESP pela SEJUSP"},
            {"url": "https://dados.mg.gov.br/dataset/remuneracao-servidores-ativos", "localizacao": "controle alteracoes mar2020,mar2021,mai2025,out2026", "uso": "lotacao SEJUSP anonimizada e quebras da folha"}
        ],
    })


def collect_alternative_2024():
    """Prova auxiliar de outra fonte oficial; nao substitui o recorte por acao."""
    search_url = API + "package_search?" + urllib.parse.urlencode({"q": "SIAFI", "rows": 100})
    search_path = fetch(search_url, "metadata/busca_siafi_catalogo.json")
    search = json.loads(search_path.read_text(encoding="utf-8"))["result"]
    pkg = package("portal_despesa_empenho")
    schema = schema_for(pkg)
    resources = resource_map(pkg)
    measure_fields = ["valor_despesa_empenhada", "valor_despesa_liquidada", "valor_pago_financeiro", "valor_liquidado_rp", "valor_pago_rp"]
    dimensions = ["unidade_orcamentaria_codigo", "unidade_orcamentaria_nome", "fonte_recurso_codigo", "fonte_recurso_descricao", "elemento_despesa_codigo", "elemento_despesa_descricao"]
    aggregate = defaultdict(lambda: [0] * len(measure_fields))
    uo_totals = defaultdict(lambda: [0] * len(measure_fields))
    count = kept = 0
    for row in rows(resource_file(pkg, resources["empenho2024"])):
        count += 1
        if row["unidade_orcamentaria_codigo"] not in {"1451", "1691", "4141"}:
            continue
        kept += 1
        key = tuple(row[field] for field in dimensions)
        for i, field in enumerate(measure_fields):
            value = cents(row[field].replace(",", "."))
            aggregate[key][i] += value
            uo_totals[row["unidade_orcamentaria_codigo"]][i] += value
    output = []
    for key, values in sorted(aggregate.items()):
        row = {"ano": 2024, **dict(zip(dimensions, key))}
        row.update({field: money(values[i]) for i, field in enumerate(measure_fields)})
        row["recorte"] = "orgao_inteiro_sem_segregacao_prisional"
        row["limite"] = "sem_acao_funcao_subfuncao_programa_UE_UPG; nao_incorporado_a_serie_por_acao"
        output.append(row)
    write_csv("alternativa_2024_por_orgao_fonte_elemento.csv", output)
    org_rows = []
    comparisons = []
    for row in rows(resource_file(pkg, resources["orgao2024"])):
        if row["unidade_orcamentaria_codigo"] in {"1451", "1691", "4141"}:
            org_rows.append({k: money(cents(v.replace(",", "."))) if k in measure_fields else v for k, v in row.items()})
            for i, field in enumerate(measure_fields):
                value = cents(row[field].replace(",", "."))
                total = uo_totals[row["unidade_orcamentaria_codigo"]][i]
                comparisons.append({"uo": row["unidade_orcamentaria_codigo"], "campo": field,
                                    "soma_empenhos": money(total), "orgao_publicado": money(value), "igual": total == value})
    write_csv("alternativa_2024_totais_orgao_publicados.csv", org_rows)
    write_json("alternativa_2024_inspecao.json", {
        "fonte": "https://dados.mg.gov.br/dataset/portal_despesa_empenho",
        "linhas_integralmente_lidas": count, "linhas_selecionadas": kept,
        "status": "fonte_alternativa_observada_insuficiente_para_substituir_serie_por_acao",
        "ausentes": ["acao", "funcao", "subfuncao", "programa", "UE", "UPG", "grupo_despesa"],
        "limite": "Nao costurada a execucao historica; UO1451 inclui outras politicas e pessoal compartilhado. ValoresRAP preservados em campos proprios.",
        "elementos_observados_UO1451": sorted({row["elemento_despesa_codigo"] + " " + row["elemento_despesa_descricao"] for row in output if row["unidade_orcamentaria_codigo"] == "1451"}),
        "pessoal": "Nao observados elementos de vencimentos/encargos na UO1451 desta fonte. Ausencia nao foi tratada como gasto zero nem como comprovacao de cobertura integral.",
        "conciliacao_dos_dois_recursos_da_alternativa": comparisons,
        "esquemas": [{"recurso": r["name"], "campos": [f["name"] for f in r.get("schema", {}).get("fields", [])]}
                     for r in schema["resources"] if "2024" in r["name"]],
        "busca_SIAFI_no_catalogo": {"url": search_url, "quantidade_resultados": search["count"], "pacotes": [p["name"] for p in search["results"]], "conclusao": "nao_encontrado_pacote_SIAFI2024_equivalente_ao2025_nesta_busca"},
    })
    write_json("fontes_alternativa_2024.json", list(MANIFEST.values()))


def qa_outputs():
    def totals(filename, fields, modern=False):
        result = defaultdict(lambda: defaultdict(int))
        for row in rows(OUT / filename):
            if row["ano"] != "2025": continue
            for field in fields:
                result[row["uo"]][field] += cents(row[field])
        return result
    historic = totals("credito_por_acao.csv", ["vr_credito_inicial", "vr_credito_autorizado"])
    modern = totals("siafi_2025_credito_agregado.csv", ["vlr_credito_inicial", "vlr_credito_autorizado"])
    checks = []
    for unit in sorted(set(historic) & set(modern)):
        for h, m in [("vr_credito_inicial", "vlr_credito_inicial"), ("vr_credito_autorizado", "vlr_credito_autorizado")]:
            a, b = historic[unit][h], modern[unit][m]
            checks.append({"verificacao": "conciliacao_credito_CGE_SIAFI2025", "uo": unit, "campo": h,
                           "CGE": money(a), "SIAFI": money(b), "diferenca": money(a-b), "igual": a == b})
    if (OUT / "execucao_por_acao.csv").exists():
        historic = totals("execucao_por_acao.csv", ["vr_empenhado", "vr_liquidado", "vr_pago"])
        modern = totals("siafi_2025_execucao_agregado.csv", ["vlr_empenhado", "vlr_liquidado", "vlr_pago_orcamentario", "vlr_pago_financeiro"])
        for unit in sorted(set(historic) & set(modern)):
            for h, m in [("vr_empenhado", "vlr_empenhado"), ("vr_liquidado", "vlr_liquidado"),
                         ("vr_pago", "vlr_pago_financeiro"), ("vr_pago", "vlr_pago_orcamentario")]:
                a, b = historic[unit][h], modern[unit][m]
                checks.append({"verificacao": "comparacao_execucao_CGE_SIAFI2025_sem_forcar_igualdade", "uo": unit,
                               "campo": h + "/" + m, "CGE": money(a), "SIAFI": money(b), "diferenca": money(a-b), "igual": a == b})
    write_csv("conciliacoes_2025.csv", checks)
    # modern agora contem execucao: consultar o credito novamente, sem reutilizar
    # uma variavel da conciliacao de etapas distintas.
    qdd_check = totals("siafi_2025_credito_agregado.csv", ["vlr_credito_inicial"])["1451"]["vlr_credito_inicial"]
    write_json("validacao.json", {"centavos_inteiros": True, "classificacao_compartilhada_nao_rateada": True,
               "conciliacoes_credito": [x for x in checks if x["verificacao"] == "conciliacao_credito_CGE_SIAFI2025"],
               "credito_inicial_1451_igual_QDD2025": qdd_check == cents("4226423171.00"),
               "QDD2025_UO1451_valor_esperado": "4226423171.00",
               "nota": "Diferencas entre fontes preservadas, nunca corrigidas por imputacao. UO1451 e total SEJUSP, sem equivalencia a total prisional."})


def summaries():
    """Somas de recortes observados; nenhuma linha e total prisional integral."""
    measures = ["vr_empenhado", "vr_liquidado", "vr_pago"]
    annual = defaultdict(lambda: [0, 0, 0])
    actions = set()
    for row in rows(OUT / "execucao_por_acao.csv"):
        key = (row["ano"], row["uo"], row["uo_nome"], row["recorte"], row["grupo"])
        for i, field in enumerate(measures):
            annual[key][i] += cents(row[field])
        actions.add(tuple(row[field] for field in ["ano", "uo", "uo_nome", "funcao", "subfuncao", "programa", "acao", "acao_nome", "recorte", "prioridade"]))
    output = []
    for key, values in sorted(annual.items()):
        row = dict(zip(["ano", "uo", "uo_nome", "recorte", "grupo"], key))
        row.update({field: money(values[i]) for i, field in enumerate(measures)})
        row["limite"] = "soma_do_recorte_observado; nao_e_total_prisional_integral; classificacao_exploratoria_nao_ratificada"
        output.append(row)
    write_csv("execucao_recortes_anuais.csv", output)
    write_csv("acoes_observadas_por_ano.csv", [dict(zip(["ano", "uo", "uo_nome", "funcao", "subfuncao", "programa", "acao", "acao_nome", "recorte", "prioridade"], key)) for key in sorted(actions)])


def finalize(years):
    """Regera somente classificacoes propostas e sinteses dos derivados existentes.

    Nao altera valor monetario, titulo original, arquivo bruto ou cobertura.
    Permite revisar a triagem sem baixar novamente as fontes integrais.
    """
    names = ["execucao_por_acao.csv", "credito_por_acao.csv", "pessoal_por_UE_UPG_historico.csv",
             "rap_historico_por_acao.csv", "pessoal_2417_UE_UPG_2025.csv", "pessoal_2417_UE_UPG_2025_com_rotulos.csv"]
    names.extend(p.name for p in OUT.glob("siafi_2025_*_agregado.csv"))
    for name in names:
        if not (OUT / name).exists():
            continue
        data = list(rows(OUT / name))
        for row in data:
            row["recorte"], row["prioridade"] = classify(row["acao_nome"], row["uo"], int(row["ano"]))
        write_csv(name, data)
    coverage = list(rows(OUT / "cobertura_execucao.csv"))
    for row in coverage:
        row["ano"] = int(row["ano"])
    report_viability(years, coverage, list(rows(OUT / "credito_por_acao.csv")))
    qa_outputs()
    summaries()


def run_collection(years, include_rap=True):
    if not set(years) <= EXERCISES:
        raise ValueError("Selecione somente anos2017-2025")
    pkg = package("despesa")
    schema = schema_for(pkg)
    dims = load_dimensions(pkg)
    schema_short = [{"recurso": r.get("name"), "campos": [{k: f[k] for k in ("name", "title", "description") if k in f}
                    for f in r.get("schema", {}).get("fields", [])]} for r in schema.get("resources", [])
                    if r.get("name") in {f"ft_despesa_{y}" for y in years}]
    write_json("esquemas_execucao.json", schema_short)
    budget = package("proposta-lei-orcamentaria")
    budget_dims = load_dimensions(budget)
    credit = collect_credit(budget, budget_dims, sorted(EXERCISES))
    modern = collect_modern(dims)
    _, coverage = collect_legacy(pkg, dims, years)
    if include_rap:
        collect_rap(years)
    report_viability(years, coverage, credit)
    enrich_staff(years)
    qa_outputs()
    summaries()
    write_json("fontes.json", list(MANIFEST.values()))
    print("MG: coleta finalizada; recortes nao equivalem ao total integral prisional.", flush=True)


def stamp():
    return datetime.now(timezone.utc).isoformat()


def norm(value):
    return "".join(c for c in unicodedata.normalize("NFKD", str(value)) if not unicodedata.combining(c)).lower()


def fetch(url, key):
    """Baixa/cacha bytes originais, com hash do arquivo efetivamente utilizado."""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / key
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        temporary = path.with_name(path.name + ".partial")
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "MonitorPrisionalRS-research/1.0"})
                with urllib.request.urlopen(req, timeout=45) as response, temporary.open("wb") as output:
                    while chunk := response.read(1024 * 1024):
                        output.write(chunk)
                temporary.replace(path)
                break
            except (OSError, urllib.error.URLError):
                if temporary.exists():
                    temporary.unlink()
                if attempt == 2:
                    raise
                time.sleep(2)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    MANIFEST[key] = {"url": url, "cache_relativo": str(path.relative_to(ROOT)).replace("\\", "/"),
                     "sha256": digest.hexdigest(), "bytes": path.stat().st_size,
                     "verificado_em_utc": stamp()}
    return path


def package(name):
    path = fetch(API + "package_show?" + urllib.parse.urlencode({"id": name}), f"metadata/{name}.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not data.get("success"):
        raise ValueError(f"CKAN nao retornou sucesso: {name}")
    return data["result"]


def res_name(resource):
    return Path(urllib.parse.urlparse(resource["url"]).path).name


def resource_map(pkg):
    return {res_name(resource).removesuffix(".csv.gz").removesuffix(".csv"): resource
            for resource in pkg["resources"]}


def resource_file(pkg, resource):
    return fetch(resource["url"], f"{pkg['name']}/{res_name(resource)}")


def schema_for(pkg):
    resource = next(r for r in pkg["resources"] if res_name(r) == "datapackage.json")
    return json.loads(resource_file(pkg, resource).read_text(encoding="utf-8"))


def rows(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8-sig", newline="") as stream:
        sample = stream.read(16384)
        stream.seek(0)
        delimiter = ";" if sample.splitlines()[0].count(";") > sample.splitlines()[0].count(",") else ","
        yield from csv.DictReader(stream, delimiter=delimiter)


def write_csv(name, data, fields=None):
    data = list(data)
    OUT.mkdir(parents=True, exist_ok=True)
    if fields is None:
        fields = list(dict.fromkeys(k for row in data for k in row))
    with (OUT / name).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(data)


def write_json(name, data):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def inspect():
    selected = {"ft_despesa_2017", "ft_despesa_2019", "ft_despesa_2023", "ft_despesa_2025",
                "dm_acao", "dm_unidade_orc", "dm_grupo_desp", "dm_fonte", "dm_programa", "dm_procedencia",
                "execucao", "credito", "restos_pagar", "restos_pagar_folha", "ft_orcamento_cred_alt"}
    for name in ("despesa", "dados-armazem-siafi-2025", "proposta-lei-orcamentaria"):
        pkg = package(name)
        schema = schema_for(pkg)
        for resource in schema.get("resources", []):
            if resource.get("name") in selected:
                print(json.dumps({"pacote": name, "recurso": resource["name"], "campos": [f['name'] for f in resource.get("schema", {}).get("fields", [])],
                                  "stats": resource.get("stats", {})}, ensure_ascii=False), flush=True)
        for resource in pkg['resources']:
            file = res_name(resource)
            if file.startswith(('dm_acao.', 'dm_unidade_orc.', 'dm_grupo_desp.', 'dm_fonte.', 'dm_programa.', 'dm_procedencia.', 'ft_orcamento_cred_alt.', 'credito.')):
                path = resource_file(pkg, resource)
                example = []
                for row in rows(path):
                    example.append(row)
                    if len(example) >= 2:
                        break
                print(json.dumps({'arquivo': file, 'amostra': example}, ensure_ascii=False), flush=True)
    write_json("fontes_inspecao.json", list(MANIFEST.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inspect", action="store_true")
    parser.add_argument("--years", type=int, nargs="+", default=sorted(EXERCISES))
    parser.add_argument("--skip-rap", action="store_true")
    parser.add_argument("--enrich-only", action="store_true")
    parser.add_argument("--rap-only", action="store_true")
    parser.add_argument("--finalize-only", action="store_true", help="Regerar triagem proposta e sinteses, preservando valores, titulos originais e cobertura")
    parser.add_argument("--alternative-2024-only", action="store_true")
    args = parser.parse_args()
    if args.alternative_2024_only:
        collect_alternative_2024()
    elif args.finalize_only:
        finalize(sorted(set(args.years)))
    elif args.rap_only:
        collect_rap(args.years)
        write_json("fontes_rap.json", list(MANIFEST.values()))
    elif args.enrich_only:
        enrich_staff(args.years)
    elif args.inspect:
        inspect()
    else:
        run_collection(sorted(set(args.years)), include_rap=not args.skip_rap)


if __name__ == "__main__":
    main()
