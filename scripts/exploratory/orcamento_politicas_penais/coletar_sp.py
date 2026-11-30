"""Coleta exploratoria de orcamento penitenciario SP, com evidencia por fonte.

Nao altera dados canonicos. Cache de fontes em outputs/temp; tabelas derivadas
em outputs/tabelas/orcamento_politicas_penais_2017_2025/sp. Usa apenas HTTP
publico e nao fornece credenciais ao webservice. PDF requer pypdf e pypdfium2.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import logging
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from pypdf import PdfReader
import pypdfium2 as pdfium

logging.getLogger("pypdf").setLevel(logging.ERROR)

ROOT = Path(__file__).resolve().parents[3]
CACHE = ROOT / "outputs/temp/orcamento_politicas_penais/sp"
OUT = ROOT / "outputs/tabelas/orcamento_politicas_penais_2017_2025/sp"
INDEX = "https://portal.fazenda.sp.gov.br/servicos/planejamento/Paginas/prestandocontas.aspx"
SOAP = "https://webservices.fazenda.sp.gov.br/WSTransparencia/TransparenciaServico.asmx"
NS = "http://fazenda.sp.gov.br/wstransparencia"
PPA_BASE = "https://portal.fazenda.sp.gov.br/servicos/planejamento/Documents/Prestando Contas/"
ANNUAL_2025 = PPA_BASE + "Prestação de Contas 2025/RELATORIO_ALESP___DESEMPENHO_ANUAL_DA_EXECUCAO_DOS_PROGRAMAS_170425.pdf"
DOWNLOAD_API = "https://portal.fazenda.sp.gov.br/acessoinformacao/_api/web/lists/getbytitle('Downloads')/items?$select=Title,Data,FileRef,Tipo_x0020_de_x0020_DownloadId&$filter=(Tipo_x0020_de_x0020_DownloadId%20eq%20590%20or%20Tipo_x0020_de_x0020_DownloadId%20eq%20679)%20and%20Data%20ge%20datetime'2017-01-01T00:00:00'&$top=1000"


def now():
    return datetime.now(timezone.utc).isoformat()


def urlquote(url):
    return urllib.parse.quote(url, safe=":/?=&%")


def amount(value):
    return str(Decimal(value.replace(".", "").replace(",", ".")))


def get(url, label, *, refresh=False, timeout=35, body=None, headers=None):
    """Cache imutavel por URL/requisicao; metadados registram coleta original."""
    identity = url + (body.decode() if body else "")
    key = hashlib.sha256(identity.encode()).hexdigest()[:12]
    suffix = ".pdf" if ".pdf" in url.lower() else ".xml" if body or "wsdl" in url.lower() else ".html"
    path = CACHE / f"{label}_{key}{suffix}"
    meta_path = path.with_suffix(path.suffix + ".json")
    if meta_path.exists() and not path.exists() and not refresh:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("status") == "error":
            return None, meta
    if path.exists() and meta_path.exists() and not refresh:
        raw = path.read_bytes()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert hashlib.sha256(raw).hexdigest() == meta["sha256"]
        return raw, meta
    meta = {"url": urlquote(url), "collected_at_utc": now(), "method": "POST" if body else "GET", "cache_path": str(path.relative_to(ROOT))}
    req = urllib.request.Request(urlquote(url), data=body, headers={"User-Agent": "MonitorPrisionalRS-pesquisa/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read(80 * 1024 * 1024 + 1)
            if len(raw) > 80 * 1024 * 1024:
                raise ValueError("fonte excedeu limite exploratorio 80 MiB")
            meta.update(status=response.status, final_url=response.url, content_type=response.headers.get("Content-Type"), last_modified=response.headers.get("Last-Modified"), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        path.write_bytes(raw)
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return raw, meta
    except (urllib.error.URLError, TimeoutError, socket.timeout, ValueError) as exc:
        meta.update(status="error", error=str(exc))
        # Erros sao evidencias da tentativa, nunca fontes com valor zero.
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return None, meta


def probe_soap(year, refresh=False):
    params = {"ano": str(year), "codigoOrgao": "38000", "codigoUo": "Consolidado", "codigoUnidadeGestora": "Consolidado", "codigoFonteRecursos": "Consolidado", "codigoFuncao": "Consolidado", "codigoSubfuncao": "Consolidado", "codigoPrograma": "Consolidado", "codigoAcao": "Consolidado", "codigoFuncionalProgramatica": "Consolidado", "codigoCategoriaDespesa": "Todos", "codigoGrupo": "Todos", "codigoModalidade": "Todos", "codigoElemento": "Todos", "flagDotacaoInicial": "true", "flagDotacaoAtual": "true", "flagEmpenhado": "true", "flagLiquidado": "true", "flagPago": "true"}
    fields = "".join(f"<{k}>{v}</{k}>" for k, v in params.items())
    body = f'<?xml version="1.0" encoding="utf-8"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><ConsultarDespesasDotacao xmlns="{NS}">{fields}</ConsultarDespesasDotacao></soap:Body></soap:Envelope>'.encode()
    raw, meta = get(SOAP, f"soap_{year}", body=body, headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": NS + "/ConsultarDespesasDotacao"}, timeout=12, refresh=refresh)
    meta["request_parameters"] = params
    rows = []
    if raw:
        try:
            xml = ET.fromstring(raw)
            meta["codigo_retorno"] = xml.findtext(f".//{{{NS}}}CodigoRetorno")
            meta["descricao_retorno"] = xml.findtext(f".//{{{NS}}}DescricaoCodigoRetorno")
            for node in xml.findall(f".//{{{NS}}}ItemDespesa"):
                rows.append({x.tag.split("}")[-1]: x.text for x in node})
        except ET.ParseError as exc:
            meta["parse_error"] = str(exc)
    meta["records"] = len(rows)
    (ROOT / meta["cache_path"]).with_suffix(".xml.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return rows, meta


def pdf_text(raw, label):
    reader = PdfReader(io.BytesIO(raw))
    source_hash = hashlib.sha256(raw).hexdigest()
    page_cache = CACHE / f"{label}_{source_hash[:10]}_pages.json"
    if page_cache.exists():
        pages = json.loads(page_cache.read_text(encoding="utf-8"))
        assert len(pages) == len(reader.pages)
    else:
        # PDFium evita os avisos CFF e e mais rapido nos suplementos extensos.
        document = pdfium.PdfDocument(raw)
        pages = []
        for page in document:
            text_page = page.get_textpage()
            pages.append(text_page.get_text_range().replace("\r\r\n", "\n").replace("\r\n", "\n"))
            text_page.close()
            page.close()
        document.close()
        page_cache.write_text(json.dumps(pages, ensure_ascii=False), encoding="utf-8")
    links = []
    for page in reader.pages:
        for annotation in page.get("/Annots", []):
            action = annotation.get_object().get("/A", {})
            if action.get("/URI"):
                links.append(str(action["/URI"]))
    return pages, sorted(set(links)), {str(k): str(v) for k, v in (reader.metadata or {}).items()}


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--years", nargs="+", type=int, default=list(range(2017, 2026)))
    ap.add_argument("--soap-years", nargs="*", type=int, default=[2017, 2019, 2023, 2025])
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--skip-bge", action="store_true")
    args = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    manifest, pdfs, soap_rows = [], [], []
    for url, label in [(SOAP + "?WSDL", "wsdl"), (INDEX, "catalogo_ppa")]:
        _, meta = get(url, label, refresh=args.refresh)
        manifest.append(meta)
    raw_catalog, meta = get(DOWNLOAD_API, "catalogo_relatorios", headers={"Accept": "application/json;odata=verbose"}, refresh=args.refresh)
    manifest.append(meta)
    catalog = json.loads(raw_catalog)["d"]["results"] if raw_catalog else []
    by_year = {}
    for item in catalog:
        year = int(item["Data"][:4])
        kind = "bge_suplemento" if item["Tipo_x0020_de_x0020_DownloadId"] == 679 else "governo_vol1"
        by_year[(year, kind)] = "https://portal.fazenda.sp.gov.br" + item["FileRef"]
    for year in args.soap_years:
        print(f"SOAP {year}", flush=True)
        rows, meta = probe_soap(year, args.refresh)
        manifest.append(meta)
        soap_rows.extend({"ano": year, **row} for row in rows)
    if not args.soap_years:
        for saved_meta in sorted(CACHE.glob("soap_*.xml.json")):
            meta = json.loads(saved_meta.read_text(encoding="utf-8"))
            meta["reused_attempt_evidence"] = True
            manifest.append(meta)
    for year in args.years:
        urls = []
        if not args.skip_bge:
            primary_kind = "bge_suplemento" if (year, "bge_suplemento") in by_year else "governo_vol1"
            if (year, primary_kind) in by_year:
                urls.append((by_year[(year, primary_kind)], primary_kind))
        # Contraprovas de programas PPA; preservadas separadas do BGE.
        if year in (2019, 2025):
            urls.append((ANNUAL_2025 if year == 2025 else PPA_BASE + f"Relatório Prestação de Contas {year}.pdf", "ppa_anual"))
        for url, kind in urls:
            label = f"{kind}_{year}"
            print(label, flush=True)
            raw, meta = get(url, label, refresh=args.refresh)
            meta.update(ano=year, tipo=kind)
            if raw and raw.startswith(b"%PDF"):
                try:
                    pages, links, metadata = pdf_text(raw, label)
                    meta.update(pdf_pages=len(pages), pdf_metadata=metadata, pdf_links=links)
                    pdfs.append((year, kind, pages, meta))
                except Exception as exc:
                    meta["parse_error"] = str(exc)
            manifest.append(meta)
    # Extratores tabulares sao executados apos as fontes; cada recorte preserva
    # seu universo. Valores de PPA e BGE nunca sao somados entre si.
    records = extract_all(pdfs)
    write_csv(OUT / "sp_execucao_fontes.csv", records, FIELDS)
    write_csv(OUT / "sp_totais_anuais.csv", [r for r in records if r.get("nivel") == "total_orgao"], FIELDS)
    write_csv(OUT / "sp_gnd_anuais.csv", [r for r in records if r.get("nivel") == "grupo"], FIELDS)
    write_csv(OUT / "sp_programas_fontes.csv", [r for r in records if r.get("nivel") == "programa"], FIELDS)
    validations = validate(records)
    (OUT / "validacao_sp.json").write_text(json.dumps(validations, ensure_ascii=False, indent=2), encoding="utf-8")
    coverage = []
    for year in args.years:
        yearly = [r for r in records if r["ano"] == year]
        totals = [r for r in yearly if r.get("nivel") == "total_orgao"]
        coverage.append({"uf": "SP", "ano": year, "status": "extraido_institucional" if totals else "lacuna", "total_rows": len(totals), "gnd_rows": sum(r.get("nivel") == "grupo" for r in yearly), "program_rows": sum(r.get("nivel") == "programa" and r["tipo_fonte"] != "ppa_anual" for r in yearly), "pago_orcamento_separado": "nao", "pago_com_rp": "sim" if totals else "nao", "rap": "inscricao_nao_processados; sem estoque/cancelamentos/pagamentos separados", "financiamento": "nao_extraido", "intraorcamentarias": totals[0]["intraorcamentarias"] if totals else "nao_conferido"})
    write_csv(OUT / "cobertura_sp.csv", coverage, list(coverage[0]) if coverage else ["uf", "ano", "status"])
    scope_evidence = []
    for year, kind, pages, meta in pdfs:
        if year == 2025 and kind == "bge_suplemento":
            for number in [122, 123, 124, 125, 235, 345]:
                text = pages[number - 1]
                lines = text.splitlines()
                selected = [line for line in lines if re.search(r"38000|38045|Administra\S+o Direta|Funda\S+o|Exclu\S+das.*Intra", line)]
                scope_evidence.append({"ano": year, "pagina_pdf": number, "source_url": meta["url"], "source_sha256": meta["sha256"], "linhas_relevantes": selected})
    (OUT / "evidencia_escopo_sp.json").write_text(json.dumps({"conferencia_temporal": "2025", "achado": "O quadro geral do BGE lista SAP 38000 na Administracao Direta e a Fundacao Prof. Dr. Manoel Pedro Pimentel 38045 separadamente no grupo Fundacao. A coleta seleciona a tabela institucional 38000, com exclusao de intraorcamentarias; nao agrega execucao propria 38045.", "limites": ["As narrativas de acoes da SAP incluem atividades da FUNAP; narrativa nao determina o universo contabil do quadro 38000.", "Despesa realizada do quadro geral nao e convertida automaticamente em liquidado.", "A exclusao de intraorcamentarias deve ser mantida ao comparar estados e antes de eventual consolidacao de parcelas indiretas."], "evidencias": scope_evidence}, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT / "sp_soap_records.json").write_text(json.dumps(soap_rows, ensure_ascii=False, indent=2), encoding="utf-8")
    report = {"generated_at_utc": now(), "collector_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "years_requested": args.years, "sources": manifest, "coverage": coverage, "records": len(records), "limitations": ["BGE e PPA possuem abrangencias diferentes; nao concatenar valores como serie unica sem conciliacao.", "Pago Orcamento + Pago de Restos e medida combinada; nao equivale a pago do orcamento corrente.", "SAP38000 nao prova universo completo de politicas penais executadas por outros orgaos.", "FUNAP nao e adicionada automaticamente a totais SAP/PPA.", "Ausencia de retorno nao significa despesa zero.", "Dotacao inicial 2021 conserva a LOA anterior ao cancelamento de valores condicionados referido na nota do quadro.", "Em 2021, GND 2, 5 e 6 nao sao exibidos no quadro; nao foram criadas linhas artificiais iguais a zero."]}
    (OUT / "manifesto_sp.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"records": len(records), "sources": len(manifest)}, ensure_ascii=False), flush=True)


FIELDS = ["uf", "ano", "tipo_fonte", "orgao_codigo", "unidade_codigo", "programa_codigo", "programa_nome", "nivel", "gnd", "categoria", "categoria_fonte", "dotacao_inicial", "dotacao_atualizada", "empenhado", "liquidado", "pago_orcamento", "pago_orcamento_mais_restos", "inscrito_rp_nao_processado", "intraorcamentarias", "pagina_pdf", "source_url", "source_sha256", "nota_fonte", "nota"]


def classify_label(label):
    low = label.lower()
    for prefix, gnd, name in [("pessoal", "1", "Pessoal e Encargos Sociais"), ("juros", "2", "Juros e Encargos da Divida"), ("outras", "3", "Outras Despesas Correntes"), ("investimentos", "4", "Investimentos"), ("invers", "5", "Inversoes Financeiras"), ("amortiza", "6", "Amortizacao da Divida")]:
        if low.startswith(prefix):
            return "grupo", gnd, name
    if low == "despesa total":
        return "total_orgao", "", "Despesa Total"
    return "categoria_economica", "", "Despesas Correntes" if "correntes" in low else "Despesas de Capital"


def extract_all(pdfs):
    records = []
    money6 = r"\s+".join([r"(-?\d[\d.]*,\d{2})"] * 6)
    label_pattern = r"(Despesas\s+Correntes|Pessoal[,]?\s+e\s+Encargos\s+Sociais|Juros\s+e\s+Encargos\s+da\s+D\S+vida|Outras\s+Despesas\s+Correntes|Despesas\s+de\s+Capital|Investimentos|Invers\S+es\s+Financeiras|Amortiza\S+o\s+de\s+D\S+vida|Despesa\s+Total)"
    for year, kind, pages, meta in pdfs:
        for page_num, page in enumerate(pages, 1):
            base = {"uf": "SP", "ano": year, "tipo_fonte": kind, "orgao_codigo": "38000", "pagina_pdf": page_num, "source_url": meta["url"], "source_sha256": meta["sha256"]}
            if kind != "ppa_anual":
                # Tabela por GND com orgao explicito; nao capturar tabelas FUNAP.
                for heading in re.finditer(r"Grupo de Despesa\s*\n\s*38000", page, re.I):
                    block = page[heading.end():]
                    # A proxima tabela nao pertence a este nivel de agregacao.
                    end = re.search(r"por Programa|Grupo de Despesa", block, re.I)
                    if end:
                        block = block[:end.start()]
                    if "Liquidado" not in block or "Restos" not in block:
                        continue
                    footer_start = block.find("Fonte:")
                    source_note = re.sub(r"\s+", " ", block[footer_start:]).strip() if footer_start >= 0 else ""
                    for match in re.finditer(label_pattern + r"\s+" + money6, block, re.I):
                        label = re.sub(r"\s+", " ", match.group(1)).strip()
                        level, gnd, category = classify_label(label)
                        vals = [amount(x) for x in match.groups()[1:]]
                        records.append({**base, "nivel": level, "gnd": gnd, "categoria": category, "categoria_fonte": label, "dotacao_inicial": vals[0], "dotacao_atualizada": vals[1], "liquidado": vals[2], "inscrito_rp_nao_processado": vals[3], "empenhado": vals[4], "pago_orcamento_mais_restos": vals[5], "intraorcamentarias": "excluidas" if re.search(r"Exclu\S+das.*?Intra", block, re.S | re.I) else "a_conferir", "nota_fonte": source_note, "nota": "Tabela institucional SAP; ultimo campo combina pago do exercicio e restos. Nao adicionar FUNAP automaticamente."})
                for heading in re.finditer(r"por Programa(?:\s+\S+)?\s*\n\s*38000", page, re.I):
                    block = page[heading.end():]
                    end = re.search(r"Fonte:", block, re.I)
                    if end:
                        block = block[:end.start()]
                    else:
                        # No suplemento de 2022, a continuacao 3814 esta no
                        # inicio do fluxo textual da mesma pagina fisica (76).
                        # Somente anexar o prefixo ate a fonte se ha linha de
                        # programa seguida dos seis valores do mesmo quadro.
                        prefix = page[:heading.start()]
                        prefix_end = re.search(r"Fonte:", prefix, re.I)
                        if prefix_end:
                            candidate = prefix[:prefix_end.start()]
                            if re.search(r"(?:^|\n)\s*38\d{2}\s*-\s*.+?\s+" + money6, candidate, re.S):
                                block += "\n" + candidate
                    for match in re.finditer(r"(?:^|\n)\s*(\d{4})\s*-\s*(.+?)\s+" + money6, block, re.S):
                        code, name = match.group(1), re.sub(r"\s+", " ", match.group(2)).strip()
                        vals = [amount(x) for x in match.groups()[2:]]
                        records.append({**base, "nivel": "programa", "programa_codigo": code, "programa_nome": name, "categoria": "Programa total", "dotacao_inicial": vals[0], "dotacao_atualizada": vals[1], "liquidado": vals[2], "inscrito_rp_nao_processado": vals[3], "empenhado": vals[4], "pago_orcamento_mais_restos": vals[5], "intraorcamentarias": "excluidas", "nota": "Recorte por programa dentro da SAP; nao somar aos totais/GND do mesmo orgao. Inclui programas legados com pagamentos de RAP."})
            else:
                if "38000" not in page or "LIQUIDADO" not in page:
                    continue
                # Exige cabecalho anual do exercicio, evitando acumulados do PPA.
                if not re.search(r"ANO\s+" + str(year), page):
                    continue
                program = re.search(r"(?:^|\n)(38\d{2})\s*-\s*([^\n]+)", page)
                value_header = re.search(r"DOTA\S+O\s+INICIAL\s+DOTA\S+O\s+ATUAL\s+LIQUIDADO\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)", page)
                if program and value_header:
                    vals = [amount(x) for x in value_header.groups()]
                    records.append({**base, "nivel": "programa", "programa_codigo": program.group(1), "programa_nome": program.group(2).strip(), "categoria": "Programa total", "dotacao_inicial": vals[0], "dotacao_atualizada": vals[1], "liquidado": vals[2], "intraorcamentarias": "nao_especificado_no_quadro", "nota": "PPA programa; abrangencia distinta do BGE, valores em reais sem centavos. Nao somar entre fontes."})
    keys = [(r["ano"], r["tipo_fonte"], r.get("programa_codigo", ""), r["categoria"]) for r in records]
    if len(set(keys)) != len(keys):
        raise ValueError("Linhas repetidas no mesmo nivel: conferir fonte antes de publicar")
    return records


def validate(rows):
    results = []
    for year in sorted(set(r["ano"] for r in rows)):
        groups = [r for r in rows if r["ano"] == year and r["tipo_fonte"] != "ppa_anual"]
        totals = [r for r in groups if r["categoria"].lower() == "despesa total"]
        details = [r for r in groups if r.get("nivel") == "grupo"]
        for total in totals:
            checks = {}
            for field in ["dotacao_inicial", "dotacao_atualizada", "liquidado", "empenhado", "inscrito_rp_nao_processado", "pago_orcamento_mais_restos"]:
                difference = sum(Decimal(r[field]) for r in details) - Decimal(total[field])
                checks[field] = {"difference": str(difference), "pass": difference == 0}
            programs = [r for r in groups if r.get("nivel") == "programa"]
            program_checks = {field: str(sum(Decimal(r[field]) for r in programs) - Decimal(total[field])) for field in checks} if programs else {}
            results.append({"ano": year, "checks_sum_gnd": checks, "rows_detail": len(details), "gnd_present": sorted(r["gnd"] for r in details), "principal_gnd_present": {"1", "3", "4"}.issubset({r.get("gnd") for r in details}), "checks_sum_programas_differences": program_checks, "empenhado_equals_liquidado_plus_rpnp": Decimal(total["empenhado"]) == Decimal(total["liquidado"]) + Decimal(total["inscrito_rp_nao_processado"])})
    return results


if __name__ == "__main__":
    main()
