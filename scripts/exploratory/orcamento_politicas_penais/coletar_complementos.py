"""Acquire public control sources for the isolated penal-budget experiment.

Raw responses are cached under outputs/temp; compact derivatives retain provenance.
This does not alter the canonical prison or budget data.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import html
import unicodedata
import xml.etree.ElementTree as ET
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
CACHE = ROOT / "outputs/temp/orcamento_politicas_penais/complementos"
OUT = ROOT / "outputs/tabelas/orcamento_politicas_penais_2017_2025/complementos"
_STN_LOCK = threading.Lock()
_STN_LAST_REQUEST = 0.0


def fetch(url: str, filename: str) -> bytes:
    global _STN_LAST_REQUEST
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / filename
    if path.exists():
        return path.read_bytes()
    if "apidatalake.tesouro.gov.br" in url:
        # The public Siconfi API documents a one-request-per-second limit.
        with _STN_LOCK:
            delay = max(0.0, 1.05 - (time.monotonic() - _STN_LAST_REQUEST))
            if delay:
                time.sleep(delay)
            _STN_LAST_REQUEST = time.monotonic()
    with urlopen(Request(url, headers={"User-Agent": "MonitorPrisionalRS research (public data)"}), timeout=90) as response:
        data = response.read()
    path.write_bytes(data)
    return data


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8-sig")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def ipca() -> dict:
    url = "https://apisidra.ibge.gov.br/values/t/1737/n1/all/v/2266/p/201701-202512"
    data = fetch(url, "ipca_1737_2266_2017_2025.json")
    items = json.loads(data)
    if not isinstance(items, list) or not items or "V" not in items[0]:
        raise ValueError("Unexpected SIDRA response")
    period_key = next(k for k, v in items[0].items() if v == "Mês (Código)")
    month_rows = []
    groups = defaultdict(list)
    for row in items[1:]:
        period = str(row[period_key])
        year, month = int(period[:4]), int(period[4:])
        value = float(row["V"])
        if not (2017 <= year <= 2025 and 1 <= month <= 12 and value > 0):
            raise ValueError(f"Unexpected IPCA item: {period}")
        groups[year].append((month, value))
        month_rows.append({"ano": year, "mes": month, "numero_indice": value, "fonte_url": url})
    annual = []
    for year in range(2017, 2026):
        values = groups[year]
        if sorted(m for m, _ in values) != list(range(1, 13)):
            raise ValueError(f"IPCA incomplete/duplicated months: {year}")
        annual.append({"ano": year, "ipca_medio": sum(v for _, v in values) / 12})
    base = annual[-1]["ipca_medio"]
    for row in annual:
        row.update({"fator_precos_medios_2025": base / row["ipca_medio"], "fonte_url": url})
    write_csv(OUT / "ipca_mensal.csv", month_rows)
    write_csv(OUT / "ipca_anual.csv", annual)
    return {"url": url, "sha256": hashlib.sha256(data).hexdigest(), "meses": len(month_rows), "anos": len(annual)}


def inspect_sources() -> None:
    sources = {
        "dca_rs_2025_id.json": "https://apidatalake.tesouro.gov.br/ords/siconfi/tt/dca?" + urlencode({"an_exercicio": 2025, "no_anexo": "DCA-Anexo I-D", "id_ente": 43}),
        "transferegov_faf_docs.html": "https://api-publica.transferegov.gestao.gov.br/fundoafundo/docs",
    }
    for name, url in sources.items():
        try:
            raw = fetch(url, name)
            if name.endswith(".json"):
                obj = json.loads(raw)
                print(json.dumps({"name": name, "keys": list(obj), "count": len(obj.get("items", [])), "sample": obj.get("items", [])[:3]}, ensure_ascii=False))
            else:
                text = raw.decode("utf-8", "replace")
                print(json.dumps({"name": name, "bytes": len(raw), "html": text[:5500]}, ensure_ascii=False))
        except Exception as e:
            print(json.dumps({"name": name, "error": str(e)}, ensure_ascii=False))


def dca_totals() -> dict:
    def collect(pair):
        uf, code, year = pair
        query = urlencode({"an_exercicio": year, "no_anexo": "DCA-Anexo I-D", "id_ente": code})
        url = "https://apidatalake.tesouro.gov.br/ords/siconfi/tt/dca?" + query
        raw = fetch(url, f"dca_{uf.lower()}_{year}_id.json")
        obj = json.loads(raw)
        if obj.get("hasMore"):
            raise ValueError(f"DCA pagination not exhausted for {uf}/{year}")
        items = obj.get("items", [])
        out = []
        for stage in ("Despesas Empenhadas", "Despesas Liquidadas", "Despesas Pagas"):
            entries = [r for r in items if r["coluna"] == stage]
            total = [r for r in entries if r["cod_conta"] == "TotalDespesas"]
            if len(total) != 1:
                raise ValueError(f"DCA total missing/ambiguous: {uf}/{year}/{stage}")
            # Each DI modality aggregate is counted once, never its child accounts.
            intra = [r for r in entries if re.fullmatch(r"DI[34]\.[1-6]\.91\.00\.00\.00", r["cod_conta"])]
            total_value = Decimal(str(total[0]["valor"]))
            intra_value = sum((Decimal(str(r["valor"])) for r in intra), Decimal(0))
            out.append({"uf": uf, "ano": year, "estagio": stage,
                        "total_inclui_intra": float(total_value), "intra_modalidade_91": float(intra_value),
                        "total_sem_intra": float(total_value - intra_value),
                        "contas_intra": ";".join(r["cod_conta"] for r in intra),
                        "fonte_url": url, "sha256": hashlib.sha256(raw).hexdigest(),
                        "observacao": "DCA consolidada do ente; subtracao dos agregados DI de modalidade 91"})
        return out
    jobs = [(uf, code, year) for uf, code in (("RS", 43), ("SP", 35), ("MG", 31)) for year in range(2017, 2026)]
    rows = []
    errors = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for job, result in zip(jobs, pool.map(lambda j: _safe(collect, j), jobs)):
            if isinstance(result, dict) and "error" in result:
                errors.append({"uf": job[0], "ano": job[2], **result})
            else:
                rows.extend(result)
    write_csv(OUT / "dca_totais_estaduais.csv", sorted(rows, key=lambda r: (r["uf"], r["ano"], r["estagio"])))
    (OUT / "dca_cobertura.json").write_text(json.dumps({"combinacoes_esperadas": 27, "combinacoes_obtidas": len(rows)//3, "erros": errors}, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"registros": len(rows), "erros": errors}


def _safe(function, argument):
    try:
        return function(argument)
    except Exception as e:
        return {"error": str(e)}


def prison_population() -> dict:
    path = ROOT / "data/raw/sisdepen/sisdepen_baseunica_2025-2_25032026-163420.xlsx"
    digest = hashlib.md5(path.read_bytes()).hexdigest()
    if digest != "a4ab2749887c49879b47b10fc72d86b4":
        raise ValueError("SISDEPEN source version differs from the validated project input")
    row_re = re.compile(rb"<(?:\w+:)?row\b[^>]*>(.*?)</(?:\w+:)?row>", re.S)
    cell_re = re.compile(rb"<(?:\w+:)?c\b([^>]*?)(?<!/)>(.*?)</(?:\w+:)?c>", re.S)
    addr_re = re.compile(rb'\br="([A-Z]+)\d+"')
    value_re = re.compile(rb"<(?:\w+:)?v>(.*?)</(?:\w+:)?v>", re.S)
    text_re = re.compile(rb"<(?:\w+:)?t\b[^>]*>(.*?)</(?:\w+:)?t>", re.S)
    columns = ["UF", "ID", "Referência", "Nome do Estabelecimento", "Tipo de Recolhimento", "4.1 População prisional | Total"]
    groups = defaultdict(list)
    with ZipFile(path) as book:
        strings = []
        if "xl/sharedStrings.xml" in book.namelist():
            strings = ["".join(item.itertext()) for item in ET.fromstring(book.read("xl/sharedStrings.xml"))]
        def decode(raw_row):
            result = {}
            for attrs, inner in cell_re.findall(raw_row):
                match = addr_re.search(attrs)
                if not match:
                    continue
                v = value_re.search(inner)
                if v:
                    token = v.group(1).decode("utf-8")
                    result[match.group(1)] = strings[int(token)] if b't="s"' in attrs else html.unescape(token)
                elif b't="inlineStr"' in attrs:
                    result[match.group(1)] = "".join(html.unescape(t.decode()) for t in text_re.findall(inner))
            return result
        headers, buffer = None, b""
        with book.open("xl/worksheets/sheet1.xml") as stream:
            while block := stream.read(4 * 1024 * 1024):
                buffer += block
                ends = list(re.finditer(rb"</(?:\w+:)?row>", buffer))
                if not ends:
                    continue
                cut = ends[-1].end()
                complete, buffer = buffer[:cut], buffer[cut:]
                for raw_row in row_re.findall(complete):
                    if headers is None:
                        headers = {label: col for col, label in decode(raw_row).items()}
                        uf_pattern = re.compile(rb'<(?:\w+:)?c\b([^>]*\br="' + headers["UF"] + rb'\d+"[^>]*)>(.*?)</(?:\w+:)?c>', re.S)
                        continue
                    cell = uf_pattern.search(raw_row)
                    if not cell:
                        continue
                    uf_value = decode(b"<c " + cell.group(1) + b">" + cell.group(2) + b"</c>").get(headers["UF"])
                    if uf_value not in ("RS", "SP", "MG"):
                        continue
                    decoded = decode(raw_row)
                    row = {key: decoded.get(headers[key], "") for key in columns}
                    ref = row["Referência"]
                    if not re.fullmatch(r"(?:201[7-9]|202[0-5])/1", ref) or row["Tipo de Recolhimento"] != "Cela física":
                        continue
                    name = unicodedata.normalize("NFKD", row["Nome do Estabelecimento"].lower())
                    name = "".join(c for c in name if not unicodedata.combining(c))
                    if re.search(r"domiciliar|monitoramento eletronico|monitoracao eletronica", name):
                        continue
                    groups[(row["UF"], int(ref[:4]))].append(row)
    rows = []
    for uf in ("RS", "SP", "MG"):
        for year in range(2017, 2026):
            items = groups[(uf, year)]
            ids = [r["ID"] for r in items]
            missing = sum(r[columns[-1]] == "" for r in items)
            if not items or missing or len(ids) != len(set(ids)) or any(not x for x in ids):
                raise ValueError(f"SISDEPEN incomplete or duplicate records: {uf}/{year}")
            rows.append({"uf": uf, "ano": year, "referencia": f"{year}/1", "estabelecimentos": len(items),
                         "populacao_junho": sum(int(Decimal(r[columns[-1]])) for r in items),
                         "populacao_ausente": missing, "fonte_md5": digest,
                         "recorte": "Cela fisica, excluidos nomes de domicilio/monitoracao", "fonte_url": "https://www.gov.br/senappen/pt-br/servicos/sisdepen/bases-de-dados"})
    write_csv(OUT / "populacao_junho.csv", rows)
    return {"combinacoes": len(rows), "md5": digest}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inspect", action="store_true")
    parser.add_argument("--dca", action="store_true")
    parser.add_argument("--populacao", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    result = ipca()
    result["consultado_em_utc"] = datetime.now(timezone.utc).isoformat()
    (OUT / "manifesto_complementos.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    if args.inspect:
        inspect_sources()
    if args.dca:
        print(json.dumps({"dca": dca_totals()}, ensure_ascii=False))
    if args.populacao:
        print(json.dumps({"populacao": prison_population()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
