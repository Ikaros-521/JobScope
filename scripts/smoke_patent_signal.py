"""专利信号双源 8766 隔离实例冒烟（API 级，2026-12-09 交付）。

覆盖：
1. GET /api/reliability/sources：google_patents 就绪（free/web_api）、cnipa 带挂起原因（瑞数拦
   自动化浏览器，2026-12-09 实测）；
2. POST /api/companies/{company}/signals/collect source=google_patents：真接口（走本机代理回退
   链）采全量 + 近三年两口径，信号与证据落库；
3. GET /api/companies/{company}/reliability：报告专业性维度出分且含专利句（近三年或仅规模变体）。

约定：打 8766 隔离实例（独立 JOBSCOPE_DATA_DIR 原生 Windows 路径，先起后跑）；本机代理
127.0.0.1:10808 需存活（或设 JOBSCOPE_PATENT_PROXY）。
"""
import json
import sys
import urllib.request

BASE = 'http://127.0.0.1:8766'
COMPANY = '杭州海康威视数字技术股份有限公司'


def call(method, path, body=None):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=180) as response:
        return response.status, json.loads(response.read().decode())


def main():
    failures = []

    status, sources = call('GET', '/api/reliability/sources')
    assert status == 200, status
    gp = (sources.get('sources') or {}).get('google_patents') or {}
    cnipa = (sources.get('sources') or {}).get('cnipa') or {}
    print('google_patents ready:', gp.get('ready'), '| transport:', gp.get('transport'))
    print('cnipa suspended reason:', str(cnipa.get('unavailable_reason') or '')[:60])
    if not gp.get('ready'):
        failures.append('google_patents 未就绪')
    if not str(cnipa.get('unavailable_reason') or '').startswith('该站瑞数'):
        failures.append('cnipa 挂起原因缺失')

    path = '/api/companies/' + urllib.request.quote(COMPANY) + '/signals/collect'
    status, outcome = call('POST', path, {'source': 'google_patents'})
    print('collect:', outcome.get('status'), '|', str(outcome.get('message'))[:100])
    signals = outcome.get('signals') or []
    values = [item.get('value') for item in signals]
    print('signals:', values)
    if outcome.get('status') not in ('completed', 'partial'):
        failures.append(f"采集未完成：{outcome.get('message')}")
    if not any((value or {}).get('total', 0) > 0 for value in values):
        failures.append('未落专利信号（total>0）')

    status, report = call('GET', '/api/companies/' + urllib.request.quote(COMPANY) + '/reliability')
    text = json.dumps(report, ensure_ascii=False)
    has_patent_sentence = ('专利' in text and '不推断技术实力' in text)
    professional = None
    for dimension in (report.get('dimensions') or []):
        if dimension.get('dimension') == 'professional':
            professional = dimension.get('score')
    print('professional score:', professional, '| patent sentence:', has_patent_sentence)
    if not has_patent_sentence:
        failures.append('报告没有专利句')
    if professional is None:
        failures.append('专业性维度未出分')

    if failures:
        print('\nFAIL:', *failures, sep='\n- ')
        sys.exit(1)
    print('\nSMOKE OK')


if __name__ == '__main__':
    main()
