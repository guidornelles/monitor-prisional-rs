"""Compacta somente nomes, cabecalhos e celulas para transporte ao Sheets.

Nao chama servicos externos nem altera o JSON de origem. Strings de celulas sao
internadas em ordem Unicode; numeros, booleanos e null mantem seu tipo original.
O roundtrip e conferido contra a projecao exata [cabecalho, *dados] de cada aba.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
INPUT = ROOT / 'outputs/tabelas/orcamento_politicas_penais_2017_2025/painel/dados_workbook.json'
OUTPUT = ROOT / 'outputs/temp/orcamento_politicas_penais/planilha/patch_sheets_compacto.json'


def serialize(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def prepare(input_path=INPUT, output_path=OUTPUT):
    original = input_path.read_bytes()
    source = json.loads(original)
    assert isinstance(source, dict) and isinstance(source.get('sheets'), list)
    projection = []
    seen_names = set()
    for sheet in source['sheets']:
        name = sheet['name']
        assert isinstance(name, str) and name and name not in seen_names
        seen_names.add(name)
        headers, rows = sheet['headers'], sheet['rows']
        assert isinstance(headers, list) and headers and isinstance(rows, list)
        assert all(isinstance(row, list) and len(row) == len(headers) for row in rows)
        all_rows = [headers, *rows]
        for row in all_rows:
            for cell in row:
                assert cell is None or isinstance(cell, (str, int, float, bool))
                if isinstance(cell, float):
                    assert math.isfinite(cell)
        projection.append({'name': name, 'rows': all_rows})

    strings = sorted({cell for sheet in projection for row in sheet['rows']
                      for cell in row if isinstance(cell, str)})
    indexes = {value: index for index, value in enumerate(strings)}
    compact = {'strings': strings, 'sheets': [
        {'name': sheet['name'], 'rows': [
            [{'t': indexes[cell]} if isinstance(cell, str) else cell for cell in row]
            for row in sheet['rows']]}
        for sheet in projection]}
    payload = serialize(compact).encode('utf-8')

    loaded = json.loads(payload)
    restored = {'sheets': [
        {'name': sheet['name'], 'rows': [
            [loaded['strings'][cell['t']] if isinstance(cell, dict) else cell
             for cell in row] for row in sheet['rows']]}
        for sheet in loaded['sheets']]}
    # Serialized comparison also distinguishes 1 from 1.0, and False from 0.
    assert serialize(restored['sheets']) == serialize(projection), 'Roundtrip divergente'
    assert input_path.read_bytes() == original, 'A origem mudou durante a leitura'
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_suffix(output_path.suffix + '.tmp')
    temporary.write_bytes(payload)
    temporary.replace(output_path)

    result = {
        'input': str(input_path.relative_to(ROOT)),
        'original_bytes': len(original),
        'original_sha256': hashlib.sha256(original).hexdigest(),
        'output': str(output_path.relative_to(ROOT)),
        'compact_bytes': len(payload),
        'compact_sha256': hashlib.sha256(payload).hexdigest(),
        'unique_strings': len(strings),
        'sheets': len(projection),
        'rows_including_headers': sum(len(sheet['rows']) for sheet in projection),
        'cells': sum(len(row) for sheet in projection for row in sheet['rows']),
        'roundtrip_exact': True,
    }
    print(json.dumps(result, ensure_ascii=True))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, default=INPUT)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    prepare(args.input.resolve(), args.output.resolve())
