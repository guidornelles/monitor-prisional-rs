"""Coleta exploratoria CAGE/RS, 2017-2025. Nao altera bases canonicas.

Brutos e caches: outputs/temp/orcamento_politicas_penais/rs/ (ignorado pelo Git).
Derivados: outputs/tabelas/orcamento_politicas_penais_2017_2025/rs/.
Valores monetarios sao somados em centavos inteiros. A fase publicada e
preservada: Pagamento pode incluir obrigacoes de exercicios anteriores;
Retencao e apresentada separadamente e nunca somada ao Pagamento.
Classificacoes tematicas e da origem sao triagem, nao ratificacao metodologica.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import codecs
import csv
import hashlib
import io
import json
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from html.parser import HTMLParser

ROOT = Path(__file__).resolve().parents[3]
CACHE = ROOT / 'outputs/temp/orcamento_politicas_penais/rs'
OUT = ROOT / 'outputs/tabelas/orcamento_politicas_penais_2017_2025/rs'
API = 'https://dados.rs.gov.br/api/3/action/'
VERSION = 'rs-cage-v2'
MONTHS = ['janeiro','fevereiro','marco','abril','maio','junho','julho',
          'agosto','setembro','outubro','novembro','dezembro']
SOURCE_DIM = [('Cod_orgao','orgao_codigo'),('Orgao','orgao'),('Cod_UO','uo_codigo'),('UO','uo'),
    ('Cod_Programa','programa_codigo'),('Programa','programa'),('Cod_Projeto','projeto_codigo'),('Projeto','projeto'),
    ('Cod_Acao','acao_codigo'),('Acao','acao'),('Cod_Categoria','categoria_codigo'),('Categoria','categoria'),
    ('Cod_grupo','gnd_codigo'),('Grupo','gnd'),('Cod_Recurso','recurso_codigo'),('Recurso','recurso'),
    ('Cod_Modalidade','modalidade_codigo'),('Modalidade','modalidade'),('Cod_Elemento','elemento_codigo'),('Elemento','elemento'),
    ('Cod_Rubrica','rubrica_codigo'),('Rubrica','rubrica'),('Cod_Contrapartida','contrapartida_codigo'),('Contrapartida','contrapartida'),
    ('Exercicio_Convenio','convenio_exercicio'),('Cod_Convenio','convenio_codigo'),
    ('Exercicio_Contrato','contrato_exercicio'),('Cod_Contrato','contrato_codigo'),('FaseGasto','fase')]
FIELDS = [x[0] for x in SOURCE_DIM]
DIM = ['ano','perimetro']+[x[1] for x in SOURCE_DIM]+['tema_proposto','origem_proposta']
IDX = {v:i for i,v in enumerate(DIM)}


def now():
    return datetime.now(timezone.utc).isoformat()


def norm(value):
    return unicodedata.normalize('NFKD', str(value or '')).encode('ascii','ignore').decode().upper()


def dump(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')


def sha(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''): h.update(block)
    return h.hexdigest()


def get(url):
    req=urllib.request.Request(url)
    for attempt in range(3):
        try:return urllib.request.urlopen(req,timeout=25)
        except Exception:
            if attempt==2:raise
            time.sleep(1+attempt)


def download(desc, offline=False):
    """Mantem cada artefato baixado; nao sobrescreve brutos existentes."""
    dest=CACHE/'brutos'/str(desc['year'])/(desc['id']+'_'+Path(urllib.parse.urlparse(desc['url']).path).name)
    meta=dest.with_suffix(dest.suffix+'.json')
    dest.parent.mkdir(parents=True,exist_ok=True)
    if dest.exists() and meta.exists():
        m=json.loads(meta.read_text(encoding='utf-8'))
        if m.get('sha256')==sha(dest):return {**desc,**m,'path':str(dest)}
        raise ValueError('Cache existente com hash divergente: '+str(dest))
    if dest.exists():
        raise ValueError('Bruto sem manifesto; nao sobrescrever: '+str(dest))
    if offline:raise FileNotFoundError('Cache ausente no modo offline: '+str(dest))
    part=dest.with_suffix(dest.suffix+'.part')
    for attempt in range(4):
        try:
            offset=part.stat().st_size if part.exists() else 0
            headers={}
            if offset:headers['Range']=f'bytes={offset}-'
            started=time.monotonic()
            with urllib.request.urlopen(urllib.request.Request(desc['url'],headers=headers),timeout=20) as r:
                append=offset>0 and r.status==206
                content_type=r.headers.get('Content-Type','');last_modified=r.headers.get('Last-Modified','')
                with part.open('ab' if append else 'wb') as f:
                    while True:
                        block=r.read1(64*1024)
                        if not block:break
                        f.write(block)
                        if time.monotonic()-started>120:raise TimeoutError('Prazo por tentativa de arquivo')
            if not zipfile.is_zipfile(part):raise ValueError('ZIP incompleto ou resposta nao ZIP')
            break
        except Exception:
            if attempt==3:raise
            time.sleep(attempt+1)
    if not zipfile.is_zipfile(part):
        raise ValueError('Resposta nao e ZIP: '+desc['url'])
    part.replace(dest)
    m={'downloaded_utc':now(),'sha256':sha(dest),'bytes':dest.stat().st_size,
       'content_type':content_type,'last_modified_http':last_modified}
    dump(meta,m)
    print(f"download {desc['year']} {desc['label']} {m['bytes']:,}",flush=True)
    return {**desc,**m,'path':str(dest)}


def cents(s):
    s=str(s).strip().replace('R$','').replace(' ','')
    if not s:return 0
    if ',' in s:s=s.replace('.','').replace(',','.')
    n=Decimal(s)*100
    if n != n.to_integral():raise ValueError('Valor com fracao de centavo: '+s)
    return int(n)


def money(n):
    if n is None:return ''
    sign='-' if n<0 else '';n=abs(n)
    return f'{sign}{n//100}.{n%100:02d}'


def perimeter(row):
    u=norm(row['UO']);o=norm(row['Orgao'])
    thematic=' '.join(norm(row[k]) for k in ['Acao','Projeto','Programa'])
    if ('PENITENCI' in u and 'FUNDO' in u) or u.strip()=='FUNDOPEN':
        return 'nucleo_fundo_penitenciario'
    if any(k in u for k in ['SERVICOS PENITENCIARIOS','SUSEPE','POLICIA PENAL']):
        return 'nucleo_susepe'
    penal_org=any(k in o for k in ['SISTEMAS PENAL','ADMINISTRACAO PENITENCIARIA','SECRETARIA DE JUSTICA E SISTEMAS PENAL'])
    if penal_org:
        if any(k in (u+' '+thematic) for k in ['SOCIOEDUCAT','FASE -','ADOLESCENTE']):
            return 'socioeducativo_excluido'
        return 'administracao_secretaria_penal_separada'
    if any(k in thematic for k in ['PRISION','PENITENCI','SUSEPE','EGRESSO','ALTERNATIVAS PENAIS']):
        return 'outras_acoes_prisionais_identificadas'
    return ''


def theme(row):
    s=norm(row['Acao']+' '+row['Projeto'])
    if 'EGRESS' in s:return 'egressos'
    if any(x in s for x in ['ALTERNATIVAS PENAIS','PENAS ALTERNATIV','PENAS RESTRITIV']):return 'alternativas_penais'
    if 'TRABALHO' in s and ('PRISION' in s or 'APENAD' in s):return 'trabalho_prisional'
    if any(x in s for x in ['SAUDE','TELEMEDICINA','ASSISTENCIA','EDUCACAO','EDUCACIONAL','JURIDICA','PSICOLOG']):return 'assistencias'
    if any(x in s for x in ['CONSTRUCAO','REFORMA','AMPLIACAO','VAGAS PRISIONAIS','APARELHAMENTO']):return 'custodia_infraestrutura'
    if any(x in s for x in ['PESSOAL','ADMINISTRATIV','REMUNERACAO','DECIMO','SERVIDOR']):return 'administracao_pessoal_sem_rateio'
    if any(x in s for x in ['PRISION','PENAL','PENITENCI','VIGILANCIA','APAC']):return 'custodia_manutencao_mista'
    return 'nao_classificado'


def origin(row):
    s=norm(row['Recurso'])
    if any(x in s for x in ['FUNPEN','FUNDO PENITENCIARIO NACIONAL','UNIAO','MINISTERIO DA JUSTICA']):return 'federal_identificado_no_rotulo'
    if 'CONVENIO' in s:return 'convenio_origem_nao_determinada'
    if 'CREDITO' in s or 'FINANCIAMENTO' in s:return 'operacao_credito_ou_financiamento'
    if 'TESOURO' in s:return 'estadual_tesouro_rotulo'
    if any(x in s for x in ['AMPARA','FUNDO PENITENCIARIO','FUNDOPEN','RECURSOS VINCULADOS A FUNDOS']):return 'estadual_fundo_rotulo'
    return 'nao_classificado'


def add(d,key,v):
    a=d.setdefault(key,[0,0,0,0,0,0])
    a[0]+=v;a[1]+=max(v,0);a[2]+=min(v,0);a[3]+=1
    a[4]+=int(v<0);a[5]+=int(v==0)


def parse_resource(desc):
    cache=CACHE/'processados'/(desc['id']+'_'+desc['sha256'][:16]+'_'+VERSION+'.json')
    if cache.exists():return json.loads(cache.read_text(encoding='utf-8'))
    result={k:desc[k] for k in ['id','year','label','url','sha256','bytes','downloaded_utc','path']}
    result['members']=[]
    with zipfile.ZipFile(desc['path']) as z:
        for info in z.infolist():
            if not info.filename.lower().endswith('.csv'):continue
            with z.open(info) as f:
                h=hashlib.sha256()
                decoder=codecs.getincrementaldecoder('utf-8-sig')();utf8=True
                for block in iter(lambda:f.read(1024*1024),b''):
                    h.update(block)
                    if utf8:
                        try:decoder.decode(block)
                        except UnicodeDecodeError:utf8=False
                if utf8:
                    try:decoder.decode(b'',final=True)
                    except UnicodeDecodeError:utf8=False
            encoding='utf-8-sig' if utf8 else 'cp1252'
            summaries={};state={};months=Counter();bad=Counter();institution={};schema=[]
            with z.open(info) as raw:
                reader=csv.reader(io.TextIOWrapper(raw,encoding=encoding,newline=''),delimiter=';')
                schema=next(reader);schema[0]=schema[0].lstrip('\ufeff')
                ix={k:i for i,k in enumerate(schema)}
                required=['Exercicio','Mes','Valor']+FIELDS
                if any(k not in ix for k in required):raise ValueError('Esquema inesperado '+desc['url'])
                for row in reader:
                    if not row:continue
                    if len(row)!=len(schema):bad['numero_campos']+=1;continue
                    try:y=int(row[ix['Exercicio']]);m=int(row[ix['Mes']]);v=cents(row[ix['Valor']])
                    except Exception:bad['ano_mes_valor']+=1;continue
                    if y!=desc['year'] or not 1<=m<=12:bad['exercicio_mes_fora_esperado']+=1;continue
                    months[m]+=1
                    phase=row[ix['FaseGasto']]
                    add(state,(m,phase,row[ix['Cod_grupo']],row[ix['Grupo']],row[ix['Cod_Modalidade']]),v)
                    r={k:row[ix[k]] for k in FIELDS}
                    per=perimeter(r)
                    if not per:continue
                    # All institutional fields and labels are preserved, without personal data.
                    key=(m,y,per,*(r[k] for k in FIELDS),theme(r),origin(r))
                    add(summaries,key,v)
                    ik=(r['Cod_orgao'],r['Orgao'],r['Cod_UO'],r['UO'],per)
                    institution[ik]=True
            member={'name':info.filename,'sha256':h.hexdigest(),'uncompressed_bytes':info.file_size,
                    'encoding':encoding,'schema':schema,'months_rows':{str(k):v for k,v in months.items()},
                    'bad_rows':dict(bad),'rows':sum(months.values()),
                    'execution':[[list(k),v] for k,v in summaries.items()],
                    'state':[[list(k),v] for k,v in state.items()],
                    'institutions':[list(k) for k in institution]}
            result['members'].append(member)
    dump(cache,result)
    print(f"parsed {desc['year']} {desc['label']} "+str([(m['name'],list(m['months_rows'])) for m in result['members']]),flush=True)
    return result


def table(name,rows,fieldnames=None):
    rows=list(rows)
    if fieldnames is None:fieldnames=list(rows[0]) if rows else []
    with (OUT/name).open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=fieldnames,extrasaction='raise');w.writeheader();w.writerows(rows)


def ensure_pdf(url,dest,offline):
    """Somente promove transferencias completas; preserva todo bruto preexistente."""
    def complete(path):
        if not path.exists():return False
        with path.open('rb') as f:
            f.seek(max(0,path.stat().st_size-2048));return b'%%EOF' in f.read()
    if complete(dest):return dest
    if offline:return dest
    if dest.exists():dest=dest.with_name(dest.stem+'__completo.pdf')
    if complete(dest):return dest
    dest.parent.mkdir(parents=True,exist_ok=True)
    mirror=url.replace('cage.fazenda.rs.gov.br','stcage.hml.rs.gov.br')
    candidates=[mirror,url,url.replace('https:','http:')]
    part=dest.with_suffix('.pdf.part');last_error=''
    for source in candidates:
        try:
            offset=part.stat().st_size if part.exists() else 0
            with urllib.request.urlopen(urllib.request.Request(source,headers={'Range':f'bytes={offset}-'} if offset else {}),timeout=20) as response:
                append=offset>0 and response.status==206
                if not append:offset=0
                expected=int(response.headers.get('Content-Length','0'))+offset
                with part.open('ab' if append else 'wb') as f:
                    for block in iter(lambda:response.read1(64*1024),b''):f.write(block)
            if expected and part.stat().st_size!=expected:raise ValueError('Content-Length incompleto')
            if not complete(part):raise ValueError('Marcador EOF ausente')
            part.replace(dest)
            dump(dest.with_suffix('.pdf.json'),{'url':url,'url_download':source,'downloaded_utc':now(),
                'bytes':dest.stat().st_size,'sha256':sha(dest),'validacao':'Content-Length_e_EOF'})
            return dest
        except Exception as exc:last_error=str(exc)
    raise IOError('PDF sem transferencia completa: '+last_error)


def bge_semantics(years,offline):
    """Vincula o rotulo Realizada a evidencia textual do volume I, por ano."""
    try:
        import fitz
    except ImportError:
        fitz=None
        from pypdf import PdfReader
    index=CACHE/'bge_indice.html'
    if not index.exists():return
    links=re.findall(r'href=[\"\']([^\"\']+\.pdf)',index.read_text(encoding='utf-8'))
    verified_pages={2017:36,2018:37,2019:41,2020:40,2021:41,2022:49,2023:47,2024:47}
    results=[]
    for year in years:
        candidates=[x for x in links if f'{year}-v-1.pdf' in x]
        if not candidates:
            results.append({'ano':year,'status':'volume_I_nao_localizado','evidencias':[]});continue
        url=urllib.parse.urljoin('https://cage.fazenda.rs.gov.br/',candidates[0])
        dest=CACHE/'bge'/Path(urllib.parse.urlparse(url).path).name
        try:
            dest=ensure_pdf(url,dest,offline)
            if not dest.exists():raise FileNotFoundError(dest)
            pdf=fitz.open(dest) if fitz else PdfReader(dest)
            pages=pdf if fitz else pdf.pages
            positions=[verified_pages[year]-1] if year in verified_pages else range(min(100,len(pages)))
            evidence=[]
            for i in positions:
                t=(pages[i].get_text(sort=True) if fitz else pages[i].extract_text()) or ''
                m=re.search(r'despesa\s+empenhada',t,re.I)
                if m:evidence.append({'pagina_pdf':i+1,'titulo_secao':'Despesa Realizada','termo':'Despesa Empenhada',
                    'trecho':t[max(0,m.start()-180):m.end()+120],
                    'status':'secao_despesa_realizada_analisa_despesa_empenhada'})
            meta=json.loads(dest.with_suffix('.pdf.json').read_text(encoding='utf-8')) if dest.with_suffix('.pdf.json').exists() else {}
            results.append({'ano':year,'url':url,'url_download':meta.get('url_download',url),
                'sha256':sha(dest),'bytes':dest.stat().st_size,'evidencias':evidence,
                'status':'evidencia_localizada' if evidence else 'sem_correspondencia_textual'})
        except Exception as exc:results.append({'ano':year,'url':url,'erro':str(exc),'evidencias':[]})
    dump(OUT/'bge_semantica_realizada.json',results)


def bge_controls(years, offline=False):
    """Extrai controles PDF sem equiparar 'realizada' a uma fase por definicao."""
    try:
        import fitz
        pdf_engine='pymupdf'
    except ImportError:
        from pypdf import PdfReader
        pdf_engine='pypdf'
    class Links(HTMLParser):
        def __init__(self):super().__init__();self.links=[]
        def handle_starttag(self,tag,attrs):
            d=dict(attrs)
            if tag=='a' and d.get('href','').lower().endswith('.pdf'):self.links.append(d['href'])
    index=CACHE/'bge_indice.html'
    if not index.exists():
        if offline:raise FileNotFoundError(index)
        with get('https://cage.fazenda.rs.gov.br/prestacao-de-contas-do-governador') as r:index.write_bytes(r.read())
    parser=Links();parser.feed(index.read_text(encoding='utf-8'))
    controls=[];projects=[];groups=[];modalities=[];elements=[];evidence=[];documents=[]
    money_re=re.compile(r'-?\d{1,3}(?:\.\d{3})*,\d{2}|-?\d+,\d{2}')
    def complete_columns(page,line,values):
        """Identifica posicoes no PDF; deriva uma unica coluna pela identidade A-R=E.

        O branco original permanece na linha_pdf. A soma das modalidades ainda
        precisa coincidir com o GND antes de admitir o escopo sem MA91.
        """
        if len(values)!=2 or pdf_engine!='pymupdf':return values,'tres_colunas_extraidas'
        words=page.get_text('words');centers=previous_columns.get('RFPE022',{})
        labels=['AUTORIZADA','REALIZADA','ECONOMIA']
        if len(centers)!=3:return values,'colunas_parciais_sem_posicao'
        code=line.strip().split()[0]
        for anchor in words:
            if anchor[4]!=code:continue
            cells=[]
            for row_y in sorted({w[1] for w in words if anchor[1]-1<w[1]<anchor[1]+26}):
                candidate=sorted((w for w in words if abs(w[1]-row_y)<1.5 and money_re.fullmatch(w[4])),key=lambda w:w[0])
                if [w[4] for w in candidate]==values:cells=candidate;break
            if not cells:continue
            slots={min(labels,key=lambda label:abs(w[2]-centers[label])):w[4] for w in cells}
            if len(slots)!=2:continue
            missing=next(label for label in labels if label not in slots)
            if missing=='ECONOMIA':derived=cents(slots['AUTORIZADA'])-cents(slots['REALIZADA'])
            elif missing=='REALIZADA':derived=cents(slots['AUTORIZADA'])-cents(slots['ECONOMIA'])
            else:derived=cents(slots['REALIZADA'])+cents(slots['ECONOMIA'])
            slots[missing]=money(derived)
            return [slots[label] for label in labels],'coluna_em_branco_calculada_A_menos_R_igual_E:'+missing
        return values,'colunas_parciais_sem_posicao'
    for year in years:
        candidates=[x for x in parser.links if (f'{year}-v-3.pdf' in x if year<=2021 else (f'{year}-v-2.pdf' in x if year<2025 else 'ii-administracao-direta-2025-p1.pdf' in x))]
        if not candidates:
            evidence.append({'ano':year,'status':'pdf_nao_localizado'});continue
        url=urllib.parse.urljoin('https://cage.fazenda.rs.gov.br/',candidates[0]);dest=CACHE/'bge'/Path(urllib.parse.urlparse(url).path).name;dest.parent.mkdir(parents=True,exist_ok=True)
        recovered=dest.with_name(dest.stem+'__completo.pdf')
        if recovered.exists():dest=recovered
        mirror=(CACHE/'bge'/Path(urllib.parse.urlparse(url).path).name)
        mirror=mirror.with_name(mirror.stem+'__espelho_oficial.pdf')
        if mirror.exists():dest=mirror
        legacy=CACHE/'bge'/f'bge_despesa_uo_{year}.pdf'
        if not dest.exists() and legacy.exists() and year not in [2019,2020,2021]:dest=legacy
        if not dest.exists():
            if offline:
                evidence.append({'ano':year,'status':'pdf_ausente_no_cache','url':url});continue
            try:
                dest=ensure_pdf(url,dest,offline)
            except Exception as exc:
                evidence.append({'ano':year,'status':'falha_download_pdf','url':url,'erro':str(exc)});continue
        with dest.open('rb') as f:
            f.seek(max(0,dest.stat().st_size-2048));has_eof=b'%%EOF' in f.read()
        if not has_eof and not offline:
            try:
                dest=ensure_pdf(url,dest,offline)
                with dest.open('rb') as f:
                    f.seek(max(0,dest.stat().st_size-2048));has_eof=b'%%EOF' in f.read()
            except Exception as exc:
                evidence.append({'ano':year,'status':'falha_recuperacao_pdf_truncado','url':url,'erro':str(exc)})
        if not has_eof:
            evidence.append({'ano':year,'status':'pdf_truncado_sem_EOF_nao_utilizado','url':url,'cache':str(dest.relative_to(ROOT))})
            continue
        try:
            pdf=fitz.open(dest) if pdf_engine=='pymupdf' else PdfReader(dest)
            pages=pdf if pdf_engine=='pymupdf' else pdf.pages
            page_count=len(pages)
        except Exception as exc:
            evidence.append({'ano':year,'status':'pdf_invalido_nao_utilizado','url':url,'cache':str(dest.relative_to(ROOT)),'erro':str(exc)})
            continue
        documents.append({'ano':year,'url':url,'cache':str(dest.relative_to(ROOT)),
            'sha256':sha(dest),'bytes':dest.stat().st_size,'paginas':page_count,'engine':pdf_engine,
            'consultado_utc':now(),'cache_mtime_utc':datetime.fromtimestamp(dest.stat().st_mtime,timezone.utc).isoformat(),
            'pdf_reparado_pelo_leitor':bool(getattr(pdf,'is_repaired',False))})
        if dest.with_suffix('.pdf.json').exists():
            documents[-1]['coleta']=json.loads(dest.with_suffix('.pdf.json').read_text(encoding='utf-8'))
        print(f'BGE {year} {len(pages)} paginas',flush=True)
        # A report's UO continues on following pages until a new UO header.
        # RFPE008 and RFPE022 are independent sequences within the same volume.
        previous_uo={};previous_columns={}
        for i,page in enumerate(pages):
            finished_core=False
            text=(page.get_text(sort=True) if pdf_engine=='pymupdf' else page.extract_text()) or ''
            normalized=norm(text)
            if not any(x in normalized for x in ['RFPE008','RFPE022']):continue
            report='RFPE008' if 'RFPE008' in normalized else 'RFPE022'
            if pdf_engine=='pymupdf':
                words=page.get_text('words');column_ends={}
                for word in words:
                    if word[1]>70 and word[4] in ['AUTORIZADA','REALIZADA','ECONOMIA']:
                        column_ends[word[4]]=max(w[2] for w in words if w[5:7]==word[5:7])
                if len(column_ends)==3:previous_columns[report]=column_ends
            if pdf_engine=='pypdf':text=page.extract_text(extraction_mode='layout') or text
            headers=list(re.finditer(r'U\.O\.?\s*:?\s*(\d{2})\.(\d{2})\s*-\s*([^\n]+)',text))
            sections=[]
            if report in previous_uo:
                leading=text[:headers[0].start()] if headers else text
                sections.append((*previous_uo[report],leading))
            for j,h in enumerate(headers):
                uo=h[1]+h[2];name=h[3].strip();n=norm(name)
                section=text[h.end():headers[j+1].start() if j+1<len(headers) else len(text)]
                sections.append((uo,name,section))
                previous_uo[report]=(uo,name)
            for uo,name,section in sections:
                n=norm(name)
                shared=year>=2019 and uo in ['0601','0633']
                if not shared and not any(s in n for s in ['SERVICOS PENITENCIARIOS','FUNDO PENITENCIARIO','SUSEPE','POLICIA PENAL']):continue
                physical=section.splitlines();joined=[];pos=0
                while pos<len(physical):
                    line=physical[pos];pos+=1
                    if re.match(r'\s*[34]\.[1-6]\.\d{2}\.\d{2}\s',line) and not money_re.findall(line):
                        for unused in range(3):
                            if pos>=len(physical) or re.match(r'\s*[34]\.[1-6]\.\d{2}\.\d{2}',physical[pos]) or 'TOTAL' in physical[pos]:break
                            line+='\n'+physical[pos];pos+=1
                            if money_re.findall(line):break
                    joined.append(line)
                for line in joined:
                    vals=money_re.findall(line)
                    label_line=line[:line.find(vals[0])].strip() if vals else line.strip()
                    if report=='RFPE022' and 'FUNDO PENITENCIARIO' in n and 'TOTAL DA U.O.' in norm(line):finished_core=True
                    gc=re.match(r'\s*([34])\.([1-6])\.00\.00\s+(.+)',line)
                    mc=re.match(r'\s*([34])\.([1-6])\.(\d{2})\.00\s+(.+)',line)
                    ec=re.match(r'\s*([34])\.([1-6])\.(\d{2})\.(\d{2})\s+(.+)',line)
                    values_status='tres_colunas_extraidas'
                    if report=='RFPE022' and (gc or mc or ec):vals,values_status=complete_columns(page,line,vals)
                    if report=='RFPE022' and len(vals)==3 and ((mc and mc[3]!='00') or (ec and ec[3]!='00' and ec[4]!='00')):
                        nature=(mc or ec)
                        record={'uf':'RS','ano':year,'uo_codigo':uo,'uo':name,'gnd_codigo':nature[2],
                            'modalidade_codigo':nature[3],'natureza_linha':label_line,'linha_pdf':line.strip(),
                            'despesa_autorizada':money(cents(vals[0])),'despesa_realizada_pdf':money(cents(vals[1])),
                            'economia_dotacao':money(cents(vals[2])),'pagina_pdf':i+1,'relatorio':'RFPE022','url':url,
                            'status':values_status}
                        if mc:modalities.append(record)
                        else:elements.append({**record,'elemento_codigo':ec[4]})
                    if 'RFPE022' in normalized and gc and len(vals)>=2:
                        # RFPE022: autorizada, realizada, economia. Blanks are not invented as zero.
                        if len(vals)==3:
                            groups.append({'uf':'RS','ano':year,'uo_codigo':uo,'uo':name,
                                'gnd_codigo':gc[2],'gnd_linha':label_line,'linha_pdf':line.strip(),
                                'despesa_autorizada':money(cents(vals[0])),
                                'despesa_realizada_pdf':money(cents(vals[1])),
                                'economia_dotacao':money(cents(vals[2])),
                                'pagina_pdf':i+1,'relatorio':'RFPE022','url':url,'status':values_status})
                    if 'RFPE008' not in normalized:continue
                    if 'TOTAL DA U.O.' in norm(line) and (len(vals)>=3 or (year==2019 and len(vals)==2 and uo.startswith('06'))):
                        fixed=money(cents(vals[-3])) if len(vals)>=3 else ''
                        controls.append({'uf':'RS','ano':year,'uo_codigo':uo,'uo':name,
                            'despesa_fixada':fixed,'despesa_autorizada':money(cents(vals[-2])),
                            'despesa_realizada_pdf':money(cents(vals[-1])),'pagina_pdf':i+1,'relatorio':'RFPE008','url':url,
                            'status_semantica':'fixada_autorizada_realizada_conforme_pdf;realizada_nao_rebatizada_como_liquidada'+(';fixada_em_branco_no_pdf' if not fixed else '')})
                        evidence.append({'ano':year,'pagina_pdf':i+1,'uo_codigo':uo,'cabecalho':'DESPESA FIXADA / DESPESA AUTORIZADA / DESPESA REALIZADA','linha':line.strip(),'url':url})
                    pc=re.match(r'\s*(\d{2}\.\d{4}\.\d{4}\.(\d)\.(\d{3}))\s+(.+)',line)
                    if pc and len(vals)>=3:
                        projects.append({'uf':'RS','ano':year,'uo_codigo':uo,'funcional_programatica':pc[1],
                            'projeto_codigo':str(int(pc[2]+pc[3])),
                            'descricao_linha':label_line,
                            'despesa_fixada':money(cents(vals[-3])),'despesa_autorizada':money(cents(vals[-2])),
                            'despesa_realizada_pdf':money(cents(vals[-1])),'pagina_pdf':i+1,'url':url,
                            'status':'extracao_automatica_tres_colunas;conferir_cobertura_projetos'})
            # All target UOs precede the penitentiary fund in these reports.
            if finished_core:break
    # Repeated headers can produce the same printed total: retain a unique evidence row.
    controls=list({(r['ano'],r['uo_codigo'],r['despesa_realizada_pdf']):r for r in controls}.values())
    for collection in [controls,groups,modalities,elements,projects]:
        for record in collection:
            record['perimetro']=('nucleo_fundo_penitenciario' if record['uo_codigo'].endswith('96') else
                ('nucleo_susepe' if record['uo_codigo'].endswith('02') else 'admin_secretaria_penal_separada'))
    table('bge_controles_uo.csv',controls,['uf','ano','uo_codigo','uo','despesa_fixada','despesa_autorizada','despesa_realizada_pdf','pagina_pdf','relatorio','url','status_semantica','perimetro'])
    table('bge_composicao_gnd.csv',groups,['uf','ano','uo_codigo','uo','gnd_codigo','gnd_linha','despesa_autorizada','despesa_realizada_pdf','economia_dotacao','pagina_pdf','relatorio','url','status','perimetro','linha_pdf'])
    table('bge_modalidades.csv',modalities,['uf','ano','uo_codigo','uo','gnd_codigo','modalidade_codigo','natureza_linha','despesa_autorizada','despesa_realizada_pdf','economia_dotacao','pagina_pdf','relatorio','url','status','perimetro','linha_pdf'])
    table('bge_elementos.csv',elements,['uf','ano','uo_codigo','uo','gnd_codigo','modalidade_codigo','natureza_linha','despesa_autorizada','despesa_realizada_pdf','economia_dotacao','pagina_pdf','relatorio','url','status','elemento_codigo','perimetro','linha_pdf'])
    scoped=[]
    for g in groups:
        matched=[m for m in modalities if all(m[k]==g[k] for k in ['ano','uo_codigo','gnd_codigo'])]
        keys=['despesa_autorizada','despesa_realizada_pdf','economia_dotacao']
        reconciled=all(sum(cents(m[k]) for m in matched)==cents(g[k]) for k in keys)
        scoped.append({**g,'escopo_contabil':'inclui_intra','status_conciliacao_modalidades':'conciliado' if reconciled else 'modalidades_parciais'})
        if reconciled:
            excluded={k:money(cents(g[k])-sum(cents(m[k]) for m in matched if m['modalidade_codigo']=='91')) for k in keys}
            scoped.append({**g,**excluded,'escopo_contabil':'exclui_modalidade_91','status_conciliacao_modalidades':'conciliado_soma_modalidades_com_gnd'})
    table('bge_composicao_gnd_escopos.csv',scoped,list(groups[0])+['escopo_contabil','status_conciliacao_modalidades'] if groups else [])
    table('bge_dotacoes_projetos_parcial.csv',projects,['uf','ano','uo_codigo','funcional_programatica','projeto_codigo','descricao_linha','despesa_fixada','despesa_autorizada','despesa_realizada_pdf','pagina_pdf','url','status','perimetro'])
    checks=[]
    for c in controls:
        matched=[g for g in groups if g['ano']==c['ano'] and g['uo_codigo']==c['uo_codigo']]
        for measure in ['despesa_autorizada','despesa_realizada_pdf']:
            total=sum(cents(g[measure]) for g in matched);expected=cents(c[measure])
            checks.append({'ano':c['ano'],'uo_codigo':c['uo_codigo'],'perimetro':c['perimetro'],
                'medida':measure,'total_rfpe008':c[measure],'soma_gnd_rfpe022':money(total),
                'diferenca':money(total-expected),'grupos_extraidos':len(matched),
                'status':'conciliado' if total==expected else 'divergencia_ou_extracao_parcial'})
    table('bge_validacao_totais_gnd.csv',checks)
    bge_intra_controls(controls,scoped,modalities)
    dump(OUT/'bge_evidencias.json',{'gerado_utc':now(),'anos_solicitados':years,'documentos':documents,'evidencias':evidence,
        'nota':'RFPE008 e RFPE022 preservam realizada como rotulo documental, sem equivaler a liquidada.'})
    reconcile_bge_csv(controls)
    bge_semantics(years,offline)


def bge_intra_controls(controls,scopes,modalities):
    """Controle independente: total com intra - MA91 direta = total sem MA91."""
    checks=[]
    for control in controls:
        same=lambda row:row['ano']==control['ano'] and row['uo_codigo']==control['uo_codigo']
        selected=[r for r in scopes if same(r)]
        incl=[r for r in selected if r['escopo_contabil']=='inclui_intra']
        excl=[r for r in selected if r['escopo_contabil']=='exclui_modalidade_91']
        ma91=[r for r in modalities if same(r) and r['modalidade_codigo']=='91']
        row={k:control[k] for k in ['ano','uo_codigo','perimetro']}
        row.update(gnds_inclui=','.join(sorted(r['gnd_codigo'] for r in incl)),
            gnds_exclui=','.join(sorted(r['gnd_codigo'] for r in excl)))
        valid=bool(incl) and row['gnds_inclui']==row['gnds_exclui']
        for measure in ['despesa_autorizada','despesa_realizada_pdf']:
            a=sum(cents(r[measure]) for r in incl);b=sum(cents(r[measure]) for r in excl)
            intra=sum(cents(r[measure]) for r in ma91)
            row[measure+'_inclui_intra']=money(a);row[measure+'_exclui_MA91']=money(b)
            row[measure+'_MA91_direta']=money(intra);row[measure+'_residuo_identidade']=money(a-b-intra)
            row[measure+'_confere_controle_UO']=a==cents(control[measure])
            valid &= a-b==intra and a==cents(control[measure])
        row['status']='conciliado' if valid else 'parcial_nao_usar_total_sem_MA91'
        checks.append(row)
    table('bge_controle_intra_uo.csv',checks)


def reconcile_bge_csv(controls=None):
    # Compare every CSV phase separately. Equality is evidence, not a semantic assumption.
    if controls is None:
        path=OUT/'bge_controles_uo.csv'
        if not path.exists():return
        with path.open(encoding='utf-8-sig',newline='') as f:controls=list(csv.DictReader(f))
    groups=[]
    if (OUT/'bge_composicao_gnd_escopos.csv').exists():
        with (OUT/'bge_composicao_gnd_escopos.csv').open(encoding='utf-8-sig',newline='') as f:groups=list(csv.DictReader(f))
    detail=OUT/'execucao_analitica_anual.csv';comparison=[]
    if detail.exists():
        totals=defaultdict(int);coverage={}
        with detail.open(encoding='utf-8-sig',newline='') as f:
            for row in csv.DictReader(f):
                for scope in ['inclui_intra']+(['exclui_modalidade_91'] if row.get('modalidade_codigo')!='91' else []):
                    totals[(int(row['ano']),str(int(row['uo_codigo'])),row['fase'],scope)]+=cents(row['valor_observado'])
                    coverage[int(row['ano'])]=row.get('status_cobertura','nao_informado')
        for c in controls:
            cg=[g for g in groups if int(g['ano'])==int(c['ano']) and str(int(g['uo_codigo']))==str(int(c['uo_codigo']))]
            raw=[g for g in cg if g['escopo_contabil']=='inclui_intra'];excluded=[g for g in cg if g['escopo_contabil']=='exclui_modalidade_91']
            same_groups={g['gnd_codigo'] for g in raw}=={g['gnd_codigo'] for g in excluded}
            raw_reconciled=sum(cents(g['despesa_realizada_pdf']) for g in raw)==cents(c['despesa_realizada_pdf'])
            for phase in ['Empenho','Liquidação','Pagamento','Retenção']:
                for scope in ['inclui_intra','exclui_modalidade_91']:
                    v=totals.get((int(c['ano']),str(int(c['uo_codigo'])),phase,scope))
                    comparable=scope=='inclui_intra' or (same_groups and raw_reconciled and bool(raw))
                    b=cents(c['despesa_realizada_pdf']) if scope=='inclui_intra' else (sum(cents(g['despesa_realizada_pdf']) for g in excluded) if comparable else None)
                    comparison.append({**c,'fase_csv':phase,'escopo_contabil_csv':scope,'valor_csv_observado':money(v),
                        'valor_bge_comparavel':money(b),'status_cobertura_csv':coverage.get(int(c['ano']),'ausente'),
                        'status_escopo_bge':'comparavel' if comparable else 'MA91_parcial_nao_comparar',
                        'diferenca_csv_menos_realizada_pdf':money(v-b) if v is not None and b is not None else '',
                        'status_comparacao':'igualdade_numerica_observada' if v is not None and v==b else 'divergencia_ou_cobertura_parcial',
                        'nota':'Conferir modalidades no PDF; igualdade nao muda definicao da fase nem autoriza somar Pagamento e Retencao.'})
    table('conciliacao_bge_fases.csv',comparison,list(controls[0])+['fase_csv','escopo_contabil_csv','valor_csv_observado','valor_bge_comparavel','status_cobertura_csv','status_escopo_bge','diferenca_csv_menos_realizada_pdf','status_comparacao','nota'] if controls else [])


def aggregate(resources,years):
    """Seleciona um arquivo por mes pelo conteudo; sobreposicoes sao auditadas."""
    alternatives=defaultdict(list);manifest=[]
    for r in resources:
        for mm in r['members']:
            md={k:v for k,v in mm.items() if k not in ['execution','state','institutions']}
            manifest.append({**{k:v for k,v in r.items() if k!='members'},**md})
            for m in mm['months_rows']:
                alternatives[(r['year'],int(m))].append((r,mm))
    selected={};overlap=[];coverage=[]
    for y in years:
        for m in range(1,13):
            choices=alternatives.get((y,m),[])
            # Prefer a genuinely monthly member, then the label that matches content.
            choices.sort(key=lambda p:(len(p[1]['months_rows'])!=1,
                norm(p[0]['label']).lower()!=MONTHS[m-1],p[0]['id']))
            if not choices:
                coverage.append({'ano':y,'mes':m,'status':'ausente','linhas':0,'arquivo':'','sha256_membro':'','alternativas':0,'divergencia_sobreposicao':False,'linhas_invalidas_arquivo':0});continue
            r,mm=choices[0];selected[(y,m)]=(r,mm)
            base={tuple(k):v for k,v in mm['state'] if int(k[0])==m}
            mismatch=False
            for ar,am in choices[1:]:
                alt={tuple(k):v for k,v in am['state'] if int(k[0])==m}
                same=(mm['sha256']==am['sha256'])
                base_pen={tuple(k):v for k,v in mm['execution'] if int(k[0])==m}
                alt_pen={tuple(k):v for k,v in am['execution'] if int(k[0])==m}
                equal=(base==alt and base_pen==alt_pen)
                mismatch|=not equal
                overlap.append({'ano':y,'mes':m,'selecionado':r['id'],'alternativa':ar['id'],
                    'sha_membro_igual':same,'agregados_estaduais_iguais':equal,
                    'regra':'um_arquivo_por_mes_conteudo; prioriza_mensal_e_rotulo_coerente'})
            coverage.append({'ano':y,'mes':m,'status':'presente_com_divergencia' if mismatch else 'presente',
                'linhas':mm['months_rows'][str(m)],'arquivo':r['id'],'sha256_membro':mm['sha256'],
                'alternativas':len(choices),'divergencia_sobreposicao':mismatch,
                'linhas_invalidas_arquivo':sum(mm['bad_rows'].values())})
    year_status={y:('completo_12_meses' if all(c['status']=='presente' and c['linhas_invalidas_arquivo']==0 for c in coverage if c['ano']==y) else 'incompleto_ou_divergente_nao_publicar_total') for y in years}
    annual={};monthly={};state_all={};institutions=set()
    for (y,m),(r,mm) in selected.items():
        for key,v in mm['execution']:
            if int(key[0])!=m:continue
            k=tuple(key[1:])
            # stats already contain positive/negative counts; combine without reclassification.
            a=annual.setdefault(k,[0]*6)
            for i in range(6):a[i]+=v[i]
            obj=dict(zip(DIM,k))
            scopes=['inclui_intra']+(['exclui_modalidade_91'] if obj['modalidade_codigo']!='91' else [])
            for scope in scopes:
                mk=(y,m,obj['perimetro'],obj['gnd_codigo'],obj['gnd'],obj['fase'],scope)
                a=monthly.setdefault(mk,[0]*6)
                for i in range(6):a[i]+=v[i]
        for key,v in mm['state']:
            if int(key[0])!=m:continue
            a=state_all.setdefault((y,*key[1:]),[0]*6)
            for i in range(6):a[i]+=v[i]
        for inst in mm['institutions']:institutions.add((y,*inst))
    rows=[]
    for k,v in sorted(annual.items()):
        obj=dict(zip(DIM,k));y=int(obj['ano']);complete=year_status[y]=='completo_12_meses'
        obj.update(uf='RS',fonte='CAGE_FPE_CSV',status_cobertura=year_status[y],
            meses_observados=','.join(str(m) for yy,m in selected if yy==y),
            valor_observado=money(v[0]),valor_anual_publicavel=money(v[0]) if complete else '',
            valor_positivo=money(v[1]),valor_negativo=money(v[2]),registros=v[3],registros_negativos=v[4],registros_zero=v[5],
            status_tema='triagem_automatica_nao_ratificada',status_origem='triagem_por_rotulo_nao_ratificada',
            observacao_fase='Pagamento_por_data_transacao_inclui_possiveis_RAP;Retencao_separada')
        rows.append(obj)
    table('execucao_analitica_anual.csv',rows)
    state_scoped={}
    for (y,phase,gnd,label,ma),v in state_all.items():
        for scope in ['inclui_intra']+(['exclui_modalidade_91'] if ma!='91' else []):
            a=state_scoped.setdefault((y,phase,gnd,label,scope),[0]*6)
            for i in range(6):a[i]+=v[i]
    state_rows=[]
    for (y,phase,gnd,label,scope),v in sorted(state_scoped.items()):
        state_rows.append({'uf':'RS','ano':y,'fase':phase,'gnd_codigo':gnd,'gnd':label,'escopo_contabil':scope,
            'valor_observado':money(v[0]),'valor_anual_publicavel':money(v[0]) if year_status[y]=='completo_12_meses' else '',
            'status_cobertura':year_status[y],'registros':v[3]})
    table('estado_total_por_fase_gnd.csv',state_rows)
    table('execucao_mensal.csv',({'uf':'RS','ano':k[0],'mes':k[1],'perimetro':k[2],
        'gnd_codigo':k[3],'gnd':k[4],'fase':k[5],'escopo_contabil':k[6],'valor':money(v[0]),'valor_positivo':money(v[1]),
        'valor_negativo':money(v[2]),'registros':v[3],'registros_negativos':v[4]} for k,v in sorted(monthly.items())))
    total={}
    composition={}
    for k,v in annual.items():
        y,per=k[:2];phase=k[IDX['fase']]
        scopes=['inclui_intra']+(['exclui_modalidade_91'] if k[IDX['modalidade_codigo']]!='91' else [])
        for scope in scopes:
            a=total.setdefault((y,per,phase,scope),[0]*6)
            for i in range(6):a[i]+=v[i]
            ck=(y,per,phase,k[IDX['gnd_codigo']],k[IDX['gnd']],scope);a=composition.setdefault(ck,[0]*6)
            for i in range(6):a[i]+=v[i]
    table('resumo_anual.csv',({'uf':'RS','ano':y,'perimetro':per,'fase':phase,'escopo_contabil':scope,
        'valor_observado':money(v[0]),'valor_anual_publicavel':money(v[0]) if year_status[y]=='completo_12_meses' else '',
        'valor_positivo':money(v[1]),'valor_negativo':money(v[2]),'registros':v[3],
        'registros_negativos':v[4],'status_cobertura':year_status[y]} for (y,per,phase,scope),v in sorted(total.items())))
    table('composicao_gnd.csv',({'uf':'RS','ano':y,'perimetro':per,'fase':phase,'gnd_codigo':gnd,'gnd':label,'escopo_contabil':scope,
        'valor_observado':money(v[0]),'valor_anual_publicavel':money(v[0]) if year_status[y]=='completo_12_meses' else '',
        'status_cobertura':year_status[y]} for (y,per,phase,gnd,label,scope),v in sorted(composition.items())))
    table('cobertura_mensal.csv',coverage)
    table('sobreposicoes_arquivos.csv',overlap,['ano','mes','selecionado','alternativa','sha_membro_igual','agregados_estaduais_iguais','regra'])
    table('inventario_institucional.csv',(dict(zip(['ano','orgao_codigo','orgao','uo_codigo','uo','perimetro'],k)) for k in sorted(institutions)))
    dump(OUT/'manifesto_fontes.json',{'gerado_utc':now(),'script_version':VERSION,'artefatos':manifest})
    dump(OUT/'status_execucao.json',{'gerado_utc':now(),'anos':year_status,
        'linhas_analiticas_anuais':len(rows),'fontes_zip':len(resources),
        'perimetros':sorted({k[1] for k in annual}),
        'limitacoes':['Dotações não constam no CSV de gastos.',
        'Valores negativos são preservados, sem interpretar todos como anulacoes de empenho.',
        'Nao ha campo explicito de RAP; Pagamento e liquidacao sao da data da transacao.',
        'Retencao e fase separada; nao somada ao pagamento.',
        'Cobertura mensal nao prova que todas as UOs do BGE estejam representadas no CSV; ausencia de UO nao equivale a zero.',
        'Classificacoes de tema e origem sao propostas automaticas nao ratificadas.',
        'Sobreposicoes de arquivos sao controladas por mes e confrontadas; nao ha deduplicacao automatica de transacoes.']})
    validate_outputs()
    return year_status


def validate_outputs():
    def read(name):
        with (OUT/name).open(encoding='utf-8-sig',newline='') as f:return list(csv.DictReader(f))
    detail=read('execucao_analitica_anual.csv');summary=read('resumo_anual.csv')
    by=defaultdict(int);negative_ok=True;publication_ok=True
    for r in detail:
        for scope in ['inclui_intra']+(['exclui_modalidade_91'] if r['modalidade_codigo']!='91' else []):
            by[(r['ano'],r['perimetro'],r['fase'],scope)]+=cents(r['valor_observado'])
        negative_ok &= cents(r['valor_observado'])==cents(r['valor_positivo'])+cents(r['valor_negativo'])
        publication_ok &= (bool(r['valor_anual_publicavel'])==(r['status_cobertura']=='completo_12_meses'))
    sums_ok=all(by[(r['ano'],r['perimetro'],r['fase'],r['escopo_contabil'])]==cents(r['valor_observado']) for r in summary)
    monthly=defaultdict(int)
    for r in read('execucao_mensal.csv'):monthly[(r['ano'],r['perimetro'],r['fase'],r['escopo_contabil'])]+=cents(r['valor'])
    months_ok=all(monthly[k]==v for k,v in by.items())
    checks={'linhas_analiticas':len(detail),'somas_analitica_resumo_conferem':sums_ok,
        'somas_mensal_anual_conferem':months_ok,'positivos_mais_negativos_igual_liquido':negative_ok,
        'bloqueio_totais_incompletos_conforme_status':publication_ok,
        'fases':sorted({r['fase'] for r in detail}),
        'nota':'Validacao aritmetica nao equivale a completude nem conciliacao documental.'}
    dump(OUT/'validacao_aritmetica.json',checks)
    assert detail and sums_ok and months_ok and negative_ok and publication_ok,checks


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--years',nargs='+',type=int,default=list(range(2017,2026)))
    ap.add_argument('--workers',type=int,default=4)
    ap.add_argument('--offline',action='store_true')
    ap.add_argument('--download-only',action='store_true')
    ap.add_argument('--bge',action='store_true',help='Extrair controles RFPE008/RFPE022 com PyMuPDF/fitz (recomendado); pypdf como alternativa limitada, sem extracao posicional.')
    ap.add_argument('--bge-only',action='store_true')
    ap.add_argument('--bge-semantics-only',action='store_true')
    args=ap.parse_args();OUT.mkdir(parents=True,exist_ok=True);CACHE.mkdir(parents=True,exist_ok=True)
    if args.bge_semantics_only:
        bge_semantics(args.years,args.offline);return
    if args.bge_only:
        bge_controls(args.years,args.offline);return
    catalog=CACHE/'catalogo_cage.json'
    if not catalog.exists():
        if args.offline:raise FileNotFoundError(catalog)
        with get(API+'package_search?q=organization:cage&rows=100') as r:raw=r.read()
        catalog.write_bytes(raw)
        packages=json.loads(raw)['result']['results']
    else:packages=json.loads(catalog.read_bytes())['result']['results']
    descriptors=[]
    for p in packages:
        m=re.match(r'(20\d{2}) - Despesa',p['title'])
        if not m or int(m[1]) not in args.years:continue
        for r in p['resources']:
            if '.zip' not in r['url'].lower():continue
            descriptors.append({'year':int(m[1]),'id':r['id'],'label':r['name'].strip(),
                'url':r['url'],'dataset':p['name'],'metadata_modified':r.get('metadata_modified','')})
    if not descriptors:raise ValueError('Nenhuma fonte localizada')
    descriptors.sort(key=lambda d:(d['year'],d['id']))
    artifacts=[];errors=[]
    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures={pool.submit(download,d,args.offline):d for d in descriptors}
        for future in cf.as_completed(futures):
            try:artifacts.append(future.result())
            except Exception as exc:
                errors.append({**futures[future],'erro':str(exc)})
                print('download_error '+str(futures[future]['year'])+' '+futures[future]['label']+' '+str(exc),flush=True)
    dump(OUT/'erros_coleta.json',errors)
    if args.download_only:
        dump(CACHE/'downloads.json',artifacts);return
    processed=[]
    for d in sorted(artifacts,key=lambda d:(d['year'],d['id'])):
        try:processed.append(parse_resource(d))
        except Exception as exc:
            errors.append({**d,'etapa':'parse','erro':str(exc)})
            print('parse_error '+str(d['year'])+' '+d['label']+' '+str(exc),flush=True)
    dump(OUT/'erros_coleta.json',errors)
    status=aggregate(processed,sorted(set(args.years)))
    if args.bge:bge_controls(args.years,args.offline)
    else:reconcile_bge_csv()
    print(json.dumps(status,ensure_ascii=True),flush=True)


if __name__=='__main__':
    csv.field_size_limit(10*1024*1024)
    main()
