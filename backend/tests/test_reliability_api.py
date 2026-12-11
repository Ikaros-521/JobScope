"""Endpoint behaviour and error codes for the company reliability API."""
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobscope.main import create_app
from jobscope.repository import Repository

SECRET = 'sk-qcc-abcdef-123456'
REAL_POST = httpx.Client.post


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv('JOBSCOPE_LLM_URL', raising=False)
    with TestClient(create_app(tmp_path)) as client:
        yield client


def model_on(monkeypatch):
    # 与 test_semantic.py / test_reliability_extract.py 同一套做法：走真实配置读取路径，只把 HTTP 挡掉。
    monkeypatch.setenv('JOBSCOPE_LLM_URL', 'https://example.com/v1/chat/completions')
    monkeypatch.setenv('JOBSCOPE_LLM_MODEL', 'test')


def mock_model(monkeypatch, content, calls=None):
    """替换 httpx.Client.post，但 TestClient 本身也继承 httpx.Client：客户端自己的请求必须原样放行。"""
    def post(self, url, **kwargs):
        if isinstance(self, TestClient):
            return REAL_POST(self, url, **kwargs)
        if calls is not None:
            calls.append(url)
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}]}, request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx.Client, 'post', post)


def add_signal(tmp_path, rule, value, evidence_id, source_class='official', company='甲公司'):
    """信号只能由采集或抽取产生；这条辅助函数直接按契约落库，好让端点层读到有依据的报告。"""
    from jobscope.reliability.models import SignalInput
    from jobscope.reliability.rubric import RULES
    repo = Repository(tmp_path)
    identity = repo.resolve_company(company)
    return repo.save_signal(SignalInput(company_id=identity['id'], dimension=RULES[rule].dimension, rule=rule,
                                        value=value, unit=RULES[rule].unit, source_class=source_class,
                                        evidence_id=evidence_id, observed_at='',
                                        collected_at='2026-11-09T00:00:00+00:00'))


def add_material(client, company='甲公司'):
    return client.post('/api/evidence', json=dict(title='年报摘要', company=company, kind='disclosure',
                                                  text='2024 年度报告：参保人数由 312 人变为 240 人')).json()['evidence']


def disable_local_source(tmp_path):
    """重新计算默认会先自动刷新本地统计；验证「手动信号如何进报告」的用例先关掉它，
    回到只对既有信号打分的口径，测试意图才不被自动刷新产出的信号盖住。"""
    from jobscope.reliability.sources import SignalSourceInput, SignalSourceStore
    SignalSourceStore(Repository(tmp_path)).save('jobscope_jobs', SignalSourceInput(mode='disabled'))


def extract_tasks(client):
    return [task for task in client.get('/api/tasks').json()['tasks'] if task.get('kind') == 'reliability_extract']


def findings_of(report):
    return [item for line in report['dimensions'] for item in line['findings']]


def test_recompute_without_signals_is_200_and_still_bounded(client):
    # 不带 body 的 POST 也要能用：重算本身不需要任何参数。
    for result in (client.post('/api/companies/甲公司/reliability'),
                   client.post('/api/companies/甲公司/reliability', json=dict(credit_code=''))):
        assert result.status_code == 200
        report = result.json()
        assert report['score'] is None
        assert report['nature'] == 'subjective_reference'
        assert report['disclaimer'] and report['limitations']
        assert len(report['dimensions']) == 6
        assert all(item['score'] is None and item['missing'] for item in report['dimensions'])


def test_latest_report_is_none_until_a_run_happened(client):
    assert client.get('/api/companies/没有的公司/reliability').json() == {'report': None}
    assert client.get('/api/companies/甲公司/reliability').json()['report'] is None
    built = client.post('/api/companies/甲公司/reliability', json=dict()).json()
    stored = client.get('/api/companies/甲公司/reliability').json()['report']
    assert stored['input_hash'] == built['input_hash'] and stored['company_id'] == built['company_id']


def test_company_path_param_is_bounded_and_blank_is_rejected(client):
    assert client.post('/api/companies/%20/reliability', json=dict()).status_code == 422
    assert client.post('/api/companies/%20/signals/collect?wait=true', json=dict(source='jobscope_jobs')).status_code == 422
    assert client.post(f"/api/companies/{'甲' * 301}/reliability", json=dict()).status_code == 422
    assert client.get('/api/companies/%20/reliability').status_code == 422


def test_new_routes_do_not_shadow_the_company_list(client):
    add_material(client)
    listing = client.get('/api/companies', params=dict(q='甲')).json()
    assert listing['companies'][0]['company'] == '甲公司'
    assert client.get('/api/companies').status_code == 200


def test_free_sources_start_enabled_and_paid_start_disabled(client):
    items = client.get('/api/reliability/sources').json()['sources']
    assert items['gsxt']['tier'] == 'free' and items['gsxt']['mode'] == 'enabled'
    assert items['jobscope_jobs']['mode'] == 'enabled'
    assert items['qcc']['tier'] == 'paid' and items['qcc']['mode'] == 'disabled'
    assert items['tyc']['mode'] == 'disabled'
    assert all(not item['key_set'] for item in items.values())


def test_no_response_ever_echoes_the_key(client):
    saved = client.put('/api/reliability/sources/qcc', json=dict(mode='enabled', key=SECRET, url='https://api.example.com/qcc'))
    assert saved.status_code == 200
    assert saved.json()['key_set'] is True and saved.json()['mode'] == 'enabled'
    assert SECRET not in saved.text and '"key"' not in saved.text
    body = client.get('/api/reliability/sources').text
    assert SECRET not in body and '"key"' not in body
    assert client.get('/api/reliability/sources').json()['sources']['qcc']['mode'] == 'enabled'


def test_enabling_a_paid_source_without_a_key_is_400(client):
    result = client.put('/api/reliability/sources/qcc', json=dict(mode='enabled'))
    assert result.status_code == 400 and '密钥' in result.json()['detail']
    assert client.put('/api/reliability/sources/nobody', json=dict(mode='disabled')).status_code == 404
    # extra='forbid'：多塞字段是输入问题，不会被当成密钥字段收下
    assert client.put('/api/reliability/sources/qcc', json=dict(mode='enabled', token=SECRET)).status_code == 422


def test_collect_refuses_sources_the_user_has_not_switched_on(client):
    paid = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc'))
    assert paid.status_code == 409 and '密钥' in paid.json()['detail']
    assert client.put('/api/reliability/sources/gsxt', json=dict(mode='disabled')).status_code == 200
    disabled = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='gsxt'))
    assert disabled.status_code == 409
    assert client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='not_a_source')).status_code == 400


def test_llm_industry_collect_persists_a_judgement_and_scores_the_industry(client, monkeypatch):
    """AI 行业判断走 transport=llm 分发：判断存为 llm_judgment 证据，行业维度按固定表折算出分。"""
    from jobscope.reliability import llm_industry

    def fake_collect(company, materials):
        assert company == '甲公司' and materials == []  # 无材料时也允许纯模型知识判断
        return dict(status='completed', message='AI 行业判断完成：通信设备·上行（模型判断，非实时数据）。',
                    signals=[dict(rule='industry_trend_llm', dimension='industry', value={'direction': 1},
                                  unit='档', source_class='llm', observed_at='', url='',
                                  text='AI 行业判断：行业「通信设备」，趋势「上行」。说明：需求增长。'
                                       '依据：模型知识。（模型判断，非实时数据）')])

    monkeypatch.setattr(llm_industry, 'collect', fake_collect)
    result = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='llm_industry')).json()
    assert result['status'] == 'completed' and result['task']['count'] == 1
    stored = client.get('/api/evidence', params=dict(company='甲公司')).json()['evidence'][0]
    assert stored['source'] == 'llm_industry' and stored['kind'] == 'llm_judgment'
    report = client.post('/api/companies/甲公司/reliability', json=dict()).json()
    industry = next(item for item in report['dimensions'] if item['dimension'] == 'industry')
    assert industry['score'] == 85.0 and industry['confidence'] == 1.0
    # 同维度还有材料登记句（0 条材料）排在前面：按规则定位 AI 判断那条。
    judgment = next(item for item in industry['findings'] if item['rule'] == 'industry_trend_llm')
    assert '模型判断，非实时数据' in judgment['text'] and judgment['source_class'] == 'llm'
    assert judgment['score'] == 85.0


def test_collect_reports_an_honest_status_without_touching_the_network(client, monkeypatch):
    # 2026-11-15 起三个浏览器来源入口全部暂停：显式选择直接 409 并说明原因，绝不发起请求。
    from jobscope.reliability.sources import SIGNAL_SOURCES
    for source in ('gsxt', 'credit_china', 'court_records'):
        blocked = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source=source))
        assert blocked.status_code == 409 and '暂停' in blocked.json()['detail']
    # 无会话时采集器会自动拉起项目浏览器（与岗位采集入口同一行为）；测试里替换成必败的
    # 假启动，断言诚实上报，绝不在测试机上开真 Chrome。浏览器通路的诚实状态用信用中国验证
    # （本用例测机制不测暂停，临时摘掉它的 suspended 标记）。
    monkeypatch.delitem(SIGNAL_SOURCES['credit_china'], 'suspended')
    from jobscope import browser as browser_module
    monkeypatch.setattr(browser_module, 'start',
                        lambda data_dir=None, source='boss': {'installed': True, 'running': False,
                                                              'message': '项目 Chrome 启动失败；请关闭占用同一配置目录的浏览器后重试。'})
    browser = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='credit_china')).json()
    # 本机有没有装 DrissionPage / 拉起是否成功，两种真实结果都可能出现。
    assert browser['status'] in {'needs_login', 'unsupported'}
    assert browser['signals'] == [] and browser['message']
    # 本地来源登记着五条规则，就必须真的算出东西，不能一直退成 unsupported。
    # 这家测试公司还没有已存岗位：R1/R2 连统计量都构不成，材料计数类照常出数。
    local = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='jobscope_jobs')).json()
    assert local['status'] == 'completed'
    assert {item['rule'] for item in local['signals']} == {
        'salary_quote_coverage', 'disclosure_available', 'industry_media_count'}
    assert '不访问网络' in local['message']


def test_local_collection_is_traceable_and_never_needs_the_browser(client, tmp_path, monkeypatch):
    from jobscope.reliability import collectors

    def boom(*args, **kwargs):
        raise AssertionError('jobscope_jobs 不该走浏览器采集路径')

    monkeypatch.setattr(collectors, 'collect', boom)
    repo = Repository(tmp_path)
    repo.save_job(dict(title='后端工程师', company='甲公司', description='负责服务端开发', location='北京',
                       salary='20-35K', url='https://jobs.example.com/1'), 'test_jobs')
    repo.save_job(dict(title='架构师', company='甲公司', description='负责架构', location='北京',
                       salary='年薪 60 万元', url='https://jobs.example.com/2'), 'test_jobs')
    repo.save_evidence(dict(title='2024 年度报告', company='甲公司', kind='disclosure',
                            text='参保人数 240 人', url='https://example.com/nbgs'), 'user_import')

    def coverage(signals, rule):
        return next(item for item in signals if item['rule'] == rule)

    first = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='jobscope_jobs')).json()
    salary = coverage(first['signals'], 'salary_quote_coverage')
    assert salary['value'] == {'known': 1, 'total': 2} and salary['source_class'] == 'platform'
    stored = {item['id']: item for item in client.get('/api/evidence', params=dict(company='甲公司')).json()['evidence']}
    # 口径必须落在证据正文里，但正文不带计算时刻：证据身份含内容哈希，带上时间每次点击都会多生一份记录。
    evidence = stored[salary['evidence_id']]
    assert evidence['url'] == '' and evidence['source'] == 'jobscope_jobs'
    assert 'salary_quote_coverage' in evidence['text'] and '不访问网络' in evidence['text']
    assert salary['collected_at'] and salary['evidence_id'] == evidence['id']
    # 自己写下的口径记录不能被自己再数一遍：按钮点第二次，公告计数不许 +1，证据与信号条数也不许增长。
    before = client.get('/api/evidence', params=dict(company='甲公司')).json()['total']
    second = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='jobscope_jobs')).json()
    assert client.get('/api/evidence', params=dict(company='甲公司')).json()['total'] == before
    assert second['signals'][0]['evidence_id'] == salary['evidence_id']
    assert coverage(second['signals'], 'disclosure_available')['value'] == {'count': 1}
    assert coverage(second['signals'], 'salary_quote_coverage')['value'] == {'known': 1, 'total': 2}
    # 两条都是 material：有了 reader 也不许冒出分数。
    report = client.post('/api/companies/甲公司/reliability', json=dict()).json()
    for dimension in ('pay', 'operations'):
        line = next(item for item in report['dimensions'] if item['dimension'] == dimension)
        assert line['score'] is None and line['confidence'] == 0
        assert [item['kind'] for item in line['findings']] == ['material']
        assert [item['score'] for item in line['findings']] == [None]


def test_collect_stores_the_page_the_signal_came_from(client, monkeypatch):
    """出处缺失等于法律兜底失效：落 evidence 时用的必须是采集器实际访问过的那个 URL。"""
    from jobscope.reliability import collectors
    from jobscope.reliability.sources import SIGNAL_SOURCES
    # 本用例测证据出处链路，不测暂停：临时摘掉信用中国的 suspended 标记。
    monkeypatch.delitem(SIGNAL_SOURCES['credit_china'], 'suspended')
    visited = 'https://public.creditchina.gov.cn/home?keyword=%E7%94%B2%E5%85%AC%E5%8F%B8'

    def fake_collect(source, company, **kwargs):
        return dict(status='completed', message='采集完成。', signals=[dict(
            rule='company_age', dimension='stability', value={'years': 8.0}, unit='年',
            source_class='official', observed_at='2015-04-01', url=visited, source=source)])

    monkeypatch.setattr(collectors, 'collect', fake_collect)
    result = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='credit_china')).json()
    signal = result['signals'][0]
    stored = client.get('/api/evidence', params=dict(company='甲公司')).json()['evidence'][0]
    assert signal['evidence_id'] == stored['id']
    assert stored['url'] == visited
    assert stored['source'] == 'credit_china' and stored['kind'] == 'disclosure'


# 付费接口的假响应：字段名来自 sources.SIGNAL_SOURCES['qcc']['fields'] 那份待校正映射。
PAID_PAYLOAD = {'data': {'result': {'establish_date': '2015-04-01',
                                    'insured_num': 240, 'insured_num_last': 312, 'case_num': 3,
                                    'avg_salary': 20000, 'city_avg_salary': 16000,
                                    'salary_sample_num': 5, 'city_job_num': 40,
                                    'revenue_current': 120000000, 'revenue_previous': 100000000,
                                    'employee_num': 240, 'employee_num_previous': 260}}}
PAID_URL = 'https://api.vendor.example/v1/company'


def enable_paid(client, monkeypatch, payload=PAID_PAYLOAD):
    """启用付费来源并把取数接到假响应上：整个测试不落一次网络。"""
    from jobscope.reliability.sources import PaidClient

    monkeypatch.setattr(PaidClient, 'fetch', lambda self, company: payload)
    result = client.put('/api/reliability/sources/qcc', json=dict(mode='enabled', key=SECRET, url=PAID_URL))
    assert result.status_code == 200
    return result


def test_a_paid_source_without_opt_in_never_reaches_the_fetch_path(client, monkeypatch):
    from jobscope.reliability import paid

    def boom(*args, **kwargs):
        raise AssertionError('未启用的付费来源不该进入取数路径')

    monkeypatch.setattr(paid, 'collect', boom)
    assert client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc')).status_code == 409


def test_a_paid_source_marked_enabled_but_keyless_is_still_not_collected(client, tmp_path, monkeypatch):
    """库里被手工写成 enabled 却没有密钥时，闸门照样拦住：取数路径一次都不能进。"""
    from jobscope.reliability import paid
    from jobscope.reliability.sources import PaidClient

    def boom(*args, **kwargs):
        raise AssertionError('没有密钥不该发起请求')

    monkeypatch.setattr(PaidClient, 'fetch', boom)
    monkeypatch.setattr(paid, 'collect', boom)
    from jobscope.reliability.sources import SignalSourceStore
    store = SignalSourceStore(Repository(tmp_path))  # 建表；写入用原始 SQL，绕开 save() 的密钥校验
    with store.repo.connection() as conn:
        conn.execute('INSERT OR REPLACE INTO signal_sources VALUES (?,?)',
                     ('qcc', json.dumps(dict(mode='enabled', tier='paid', url=PAID_URL))))
    result = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc'))
    assert result.status_code == 409 and '密钥' in result.json()['detail']


def test_an_enabled_paid_source_collects_and_never_stores_the_key(client, monkeypatch, tmp_path):
    from jobscope.reliability import collectors

    def no_browser(*args, **kwargs):
        raise AssertionError('付费来源不该走浏览器采集')

    monkeypatch.setattr(collectors, 'collect', no_browser)
    enable_paid(client, monkeypatch)
    result = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc'))
    assert result.status_code == 200
    body = result.json()
    assert body['status'] == 'completed'
    assert {item['rule'] for item in body['signals']} == {
        'company_age', 'insured_headcount_trend', 'judicial_case_ratio',
        'pay_vs_city_median', 'disclosure_revenue_trend', 'disclosure_headcount_trend'}
    assert all(item['source_class'] == 'paid_api' for item in body['signals'])
    assert SECRET not in result.text
    stored = client.get('/api/evidence', params=dict(company='甲公司'))
    assert SECRET not in stored.text
    for item in stored.json()['evidence']:
        # 出处是配置里的接口地址本身：密钥走请求头，绝不进 URL、也不进证据正文。
        assert item['url'] == PAID_URL and item['source'] == 'qcc'
        assert item['kind'] == 'paid_api_record'
    with Repository(tmp_path).connection() as conn:
        rows = [row[0] for row in conn.execute('SELECT payload FROM evidence').fetchall()]
    assert all(SECRET not in row for row in rows)


def test_paid_signals_are_the_first_thing_that_can_actually_score_stability(client, monkeypatch):
    enable_paid(client, monkeypatch)
    client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc'))
    report = client.post('/api/companies/甲公司/reliability', json=dict()).json()
    stability = next(item for item in report['dimensions'] if item['dimension'] == 'stability')
    assert stability['score'] is not None and report['score'] is not None
    assert {item['source_class'] for item in stability['findings']} == {'paid_api'}
    assert report['evidence_ids'] and stability['evidence_ids']


def test_recollecting_the_same_paid_payload_does_not_grow_the_evidence_trail(client, monkeypatch):
    enable_paid(client, monkeypatch)
    first = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc')).json()
    total = client.get('/api/evidence', params=dict(company='甲公司')).json()['total']
    second = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc')).json()
    assert client.get('/api/evidence', params=dict(company='甲公司')).json()['total'] == total
    assert [item['evidence_id'] for item in second['signals']] == [item['evidence_id'] for item in first['signals']]


def test_a_paid_response_that_is_not_an_object_is_reported_without_any_signal(client, monkeypatch):
    enable_paid(client, monkeypatch, payload='网关返回了一段 HTML')
    result = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc')).json()
    assert result['status'] == 'unsupported' and result['signals'] == []
    assert result['message']
    assert client.get('/api/evidence', params=dict(company='甲公司')).json()['total'] == 0


def test_paid_records_are_not_fed_back_into_the_model_as_material(client, monkeypatch):
    """付费接口原文是取数结果，不是给抽取器的材料：否则厂商字段会第二轮变成「证据」。"""
    from jobscope.reliability import extract

    def no_model(*args, **kwargs):
        raise AssertionError('没有可抽取材料时不该调用模型')

    monkeypatch.setattr(extract, 'extract', no_model)
    enable_paid(client, monkeypatch)
    client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc'))
    result = client.post('/api/companies/甲公司/signals/extract?wait=true', json=dict()).json()
    assert result['status'] == 'skipped' and result['evidence'] == 0



def test_twelve_local_jobs_score_pay_and_professional_offline(client, tmp_path):
    """P1 验收：12 条已存岗位（≥3 完整 JD、≥8 同城可解析报价），不联网、不配模型，
    只跑本地采集与重算，pay 与 professional 必须出分，综合覆盖度显著高于 P0 的 0.22。"""
    full_jd = ('岗位职责：\n负责核心服务开发，支撑日活 500 万的业务\n'
               '任职要求：\n3 年以上 Python 后端经验，熟悉 MySQL、Redis 与 Kubernetes\n'
               '经验：3-5年\n学历：本科')
    repo = Repository(tmp_path)
    for index in range(8):
        repo.save_job(dict(title=f'后端工程师{index}', company='甲公司', location='北京',
                           salary='35-45K', description=full_jd, url=f'https://jobs.example.com/{index}',
                           description_status='complete'), 'test_jobs')
    repo.save_job(dict(title='架构师', company='甲公司', location='北京', salary='年薪 80 万元',
                       description=full_jd, url='https://jobs.example.com/9', description_status='complete'), 'test_jobs')
    for index in range(3):
        repo.save_job(dict(title=f'产品经理{index}', company='甲公司', location='北京', salary='面议',
                           description=full_jd, url=f'https://jobs.example.com/p{index}',
                           description_status='listing'), 'test_jobs')
    for index in range(7):
        repo.save_job(dict(title=f'测试工程师{index}', company='乙公司', location='北京',
                           salary='15-25K', description='负责测试\n经验：3-5年\n学历：本科',
                           url=f'https://jobs.example.com/t{index}', description_status='listing'), 'test_jobs')
    for index in range(7):
        repo.save_job(dict(title=f'运维工程师{index}', company='乙公司', location='北京',
                           salary='25-35K', description='负责运维\n经验：3-5年\n学历：本科',
                           url=f'https://jobs.example.com/o{index}', description_status='listing'), 'test_jobs')

    collected = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='jobscope_jobs')).json()
    assert collected['status'] == 'completed'
    assert {item['rule'] for item in collected['signals']} == {
        'salary_quote_coverage', 'disclosure_available', 'pay_vs_city_median', 'jd_specificity',
        'industry_media_count'}
    pay_signal = next(item for item in collected['signals'] if item['rule'] == 'pay_vs_city_median')
    # 分层口径：同层（技术·3-5年·本科）8 条本公司 vs 同城同层 22 条（含本公司），中位 40000/30000。
    assert pay_signal['value'] == {'ratio': 1.333, 'company_jobs': 8, 'city_jobs': 22,
                                   'company_median': 40000.0, 'city_median': 30000.0}

    report = client.post('/api/companies/甲公司/reliability', json=dict()).json()
    dimensions = {item['dimension']: item for item in report['dimensions']}
    assert dimensions['pay']['score'] == 95.0          # 比值 1.333 ≥ 1.2
    # 原始数字随句子一起落库：前端的事实小图只画 data 里声明过的数字，不从文字反解析。
    assert dimensions['pay']['findings'][0]['data'] == pay_signal['value']
    assert dimensions['professional']['score'] is not None
    assert dimensions['professional']['findings'][0]['data']['jobs'] == 9
    for name in ('stability', 'people', 'operations', 'industry'):
        assert dimensions[name]['score'] is None, name
    assert dimensions['industry']['findings'][0]['rule'] == 'industry_media_count'
    assert dimensions['industry']['findings'][0]['kind'] == 'material'
    # 覆盖度 = pay(0.20) + professional(0.12) 的权重和，显著高于 P0 只有 stability 时的 0.22。
    assert report['confidence'] == 0.32 and report['score'] is not None
    assert '"score":null' in client.get('/api/companies/甲公司/reliability').text
    # 幂等：同一输入重复重算 input_hash 不变（P0 修过的行为不许退化）。
    first_hash = report['input_hash']
    assert client.post('/api/companies/甲公司/reliability', json=dict()).json()['input_hash'] == first_hash
    again = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='jobscope_jobs')).json()
    assert [item['evidence_id'] for item in again['signals']] == [item['evidence_id'] for item in collected['signals']]


def test_history_endpoint_serves_one_company_trend_only(client, tmp_path):
    """单公司历史趋势：diff 只归因到这家公司自己两次快照之间变了的规则，读路径不写任何行。"""
    disable_local_source(tmp_path)
    assert client.get('/api/companies/甲公司/reliability/history').json() == {'history': None}
    add_signal(tmp_path, 'company_age', {'years': 8}, 'E-' + 'a' * 24)
    client.post('/api/companies/甲公司/reliability', json=dict())
    add_signal(tmp_path, 'pay_vs_city_median', {'company_median': 20000, 'city_median': 18000, 'ratio': 1.11,
                                                'company_jobs': 5, 'city_jobs': 30}, 'E-' + 'b' * 24)
    add_signal(tmp_path, 'disclosure_available', {'count': 3}, 'E-' + 'c' * 24, source_class='official')
    client.post('/api/companies/甲公司/reliability', json=dict())
    history = client.get('/api/companies/甲公司/reliability/history').json()['history']
    assert history['company'] == '甲公司' and len(history['items']) == 2
    # assessment 的分数变化归因到规则；material 只报登记出现，不带任何数字。
    diff = history['diffs'][0]
    assert [item['rule'] for item in diff['rules']] == ['pay_vs_city_median']
    assert diff['rules'][0]['before'] is None and diff['rules'][0]['after'] == 80.0
    assert [item['rule'] for item in diff['materials']] == ['disclosure_available']
    assert diff['materials'][0]['appeared'] is True
    # 再加一家公司：乙的任何东西都不出现在甲的趋势里——趋势只对比同一家公司自己。
    add_signal(tmp_path, 'company_age', {'years': 2}, 'E-' + 'd' * 24, company='乙公司')
    client.post('/api/companies/乙公司/reliability', json=dict())
    other = client.get('/api/companies/乙公司/reliability/history').json()['history']
    assert other['company'] == '乙公司' and len(other['items']) == 1 and other['diffs'] == []
    assert '乙' not in json.dumps(history, ensure_ascii=False)
    # 读路径不写行：两次 GET 之后 companies 表里只有那两家真实重算过的公司。
    assert client.get('/api/companies/没有的公司/reliability/history').json() == {'history': None}
    with Repository(tmp_path).connection() as conn:
        assert conn.execute('SELECT count(*) FROM companies').fetchone()[0] == 2


def test_extracted_team_size_statements_aggregate_into_one_signal(client, tmp_path, monkeypatch):
    """模型逐条材料交原始数字，聚合在代码里完成：两条相容自述 → 一条 median/statements/compatible 信号。"""
    model_on(monkeypatch)
    first = client.post('/api/evidence', json=dict(title='岗位描述', company='甲公司', kind='company_statement',
                                                   text='团队规模 30 人，后端组 12 人')).json()['evidence']
    second = client.post('/api/evidence', json=dict(title='公司介绍', company='甲公司', kind='company_statement',
                                                    text='我们是一支约 45 人的团队')).json()['evidence']
    content = json.dumps(dict(signals=[
        dict(rule='team_size_statement', dimension='people', value={'size': 30}, evidence_id=first['id']),
        dict(rule='team_size_statement', dimension='people', value={'size': 45}, evidence_id=second['id']),
    ]), ensure_ascii=False)
    mock_model(monkeypatch, content)
    result = client.post('/api/companies/甲公司/signals/extract?wait=true', json=dict()).json()
    assert result['status'] == 'completed' and result['accepted'] == 1
    saved = result['signals'][0]
    assert saved['value'] == {'median_size': 37.5, 'statements': 2, 'compatible': 2}
    # 锚条与参与编号都留在任务说明里：出处链查得回去。
    assert first['id'] in result['message'] and second['id'] in result['message']
    report = client.post('/api/companies/甲公司/reliability', json=dict()).json()
    people = next(item for item in report['dimensions'] if item['dimension'] == 'people')
    assert people['score'] == 90.0 and people['findings'][0]['evidence_id'] in (first['id'], second['id'])
    assert '相互兼容' in people['findings'][0]['text']


def test_extract_aggregation_includes_stored_primitive_staff_range(client, tmp_path, monkeypatch):
    """2026-11-15 起：公开页工商照面的人员规模（原始形态已存信号）与 JD 团队自述一起聚合。

    signals() 每规则只留最新一条，不把已存原始形态拉回聚合就会被本轮结果顶掉；
    聚合形态（median_size）与同证据编号的重复自述都不参与。
    """
    model_on(monkeypatch)
    jd = client.post('/api/evidence', json=dict(title='岗位描述', company='甲公司', kind='company_statement',
                                                text='公司整体约 9000 人，本团队为平台组')).json()['evidence']
    # 公开页采集落库的原始形态（official，人员规模登记口径）；web_company_profile 快照
    # 只能由快查管线落库，这里与真实管线同路径直接写 repo。
    from jobscope.reliability.models import SignalInput
    from jobscope.repository import now
    from jobscope.reliability.rubric import RULES
    repo = client.app.state.repo
    identity = repo.resolve_company('甲公司')
    snapshot = repo.save_evidence(dict(title='企业信息快照', company='甲公司', kind='web_company_profile',
                                       text='法定代表人：张三\n人员规模：10000人以上'), 'qcc_web')
    stored = repo.save_signal(SignalInput(company_id=identity['id'], dimension=RULES['team_size_statement'].dimension,
                                          rule='team_size_statement', value={'size': 10000}, unit='人',
                                          source_class='official', evidence_id=snapshot['id'],
                                          observed_at='', collected_at=now()))
    content = json.dumps(dict(signals=[
        dict(rule='team_size_statement', dimension='people', value={'size': 9000}, evidence_id=jd['id']),
    ]), ensure_ascii=False)
    mock_model(monkeypatch, content)
    result = client.post('/api/companies/甲公司/signals/extract?wait=true', json=dict()).json()
    assert result['status'] == 'completed'
    saved = next(item for item in result['signals'] if item['rule'] == 'team_size_statement')
    # 两条公司级自述（登记人员规模 10000 + JD 约 9000）相容聚合。
    assert saved['value'] == {'median_size': 9500.0, 'statements': 2, 'compatible': 2}
    assert snapshot['id'] in result['message'] and jd['id'] in result['message']


def test_complete_job_descriptions_enter_the_extractor_but_summaries_do_not(client, tmp_path, monkeypatch):
    """R3 的「团队 N 人」写在岗位描述里：完整 JD 的岗位证据进材料，列表摘要仍然不进。"""
    model_on(monkeypatch)
    repo = Repository(tmp_path)
    repo.save_job(dict(title='后端工程师', company='甲公司', description='岗位职责：\n负责核心服务开发，团队 500 人',
                       location='北京', salary='20-35K', url='https://jobs.example.com/1',
                       description_status='complete'), 'test_jobs')
    repo.save_job(dict(title='客服专员', company='甲公司', description='客服',
                       location='北京', salary='8-12K', url='https://jobs.example.com/2',
                       description_status='listing'), 'test_jobs')
    jd_evidence = next(item for item in repo.evidence(include_job_postings=True)
                       if item['kind'] == 'job_posting' and '团队 500 人' in item['text'])
    summary_evidence = next(item for item in repo.evidence(include_job_postings=True)
                            if item['kind'] == 'job_posting' and '团队 500 人' not in item['text'])
    content = json.dumps(dict(signals=[
        dict(rule='team_size_statement', dimension='people', value={'size': 500}, evidence_id=jd_evidence['id']),
        dict(rule='team_size_statement', dimension='people', value={'size': 3}, evidence_id=summary_evidence['id']),
    ]), ensure_ascii=False)
    mock_model(monkeypatch, content)
    result = client.post('/api/companies/甲公司/signals/extract?wait=true', json=dict()).json()
    assert result['evidence'] == 1 and result['status'] == 'completed'
    # 摘要那一条被整批校验拒掉：evidence_id 不在传入材料里；完整 JD 那条只有一份自述，不成聚合、原样入库。
    assert '不在传入的证据里' in result['message']
    assert result['accepted'] == 1
    saved = result['signals'][0]
    assert saved['value'] == {'size': 500}
    assert saved['source_class'] == 'platform' and saved['evidence_id'] == jd_evidence['id']
def test_reading_a_report_does_not_leave_a_company_row_behind(client, tmp_path):
    """GET 是读操作：查一个拼错的公司名必须在 companies 表里什么都不留。"""
    def rows():
        with Repository(tmp_path).connection() as conn:
            return conn.execute('SELECT count(*) FROM companies').fetchone()[0]

    assert rows() == 0
    for name in ('拼错了的公搜', '甲公司'):
        assert client.get(f'/api/companies/{name}/reliability').json() == {'report': None}
    assert client.get('/api/companies/甲公司/reliability', params=dict(credit_code='91110000' + 'MA01ABCD7X')).json() == {'report': None}
    assert rows() == 0
    # 空白名同样只是 422，不写行。
    assert client.get('/api/companies/%20/reliability').status_code == 422
    assert rows() == 0
    # POST 重算仍然创建实体，这是对的。
    built = client.post('/api/companies/甲公司/reliability', json=dict()).json()
    assert rows() == 1
    assert client.get('/api/companies/甲公司/reliability').json()['report']['input_hash'] == built['input_hash']
    assert rows() == 1


def test_public_api_advanced_paid_configuration_and_omitted_values(client, monkeypatch):
    from jobscope.reliability.sources import SIGNAL_SOURCES, PaidClient
    fields = json.loads(json.dumps(SIGNAL_SOURCES['qcc']['fields']))
    fields['company_age'][0]['founded_date'] = ['registered_on']
    body = dict(mode='enabled', key=SECRET, url='http://127.0.0.1:9800/company',
                auth_header='X-Vendor-Key', auth_prefix='Token ', company_param='keyword', fields=fields)
    response = client.put('/api/reliability/sources/qcc', json=body)
    assert response.status_code == 200
    saved = response.json()
    assert saved['ready'] and saved['unavailable_reason'] == ''
    assert saved['auth_prefix'] == 'Token ' and saved['auth_header'] == 'X-Vendor-Key'
    assert saved['company_param'] == 'keyword' and saved['fields'] == fields
    assert SECRET not in response.text
    response = client.put('/api/reliability/sources/qcc', json=dict(mode='enabled'))
    assert response.json()['auth_prefix'] == 'Token ' and response.json()['fields'] == fields
    seen = []

    def fetch(self, company):
        seen.append((self.config['auth_prefix'], self.config['company_param']))
        return {'registered_on': '2015-04-01'}

    monkeypatch.setattr(PaidClient, 'fetch', fetch)
    response = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc'))
    assert response.json()['status'] == 'partial'
    assert len(response.json()['signals']) == 1 and seen == [('Token ', 'keyword')]
    assert response.json()['task']['count'] == 1
    assert client.get('/api/reliability/sources').json()['sources']['qcc']['last_run']['id'] == response.json()['task']['id']


@pytest.mark.parametrize('patch,code', [
    ({'url': 'file:///tmp/company'}, 422), ({'url': 'https://user:pw@vendor.example/'}, 422),
    ({'url': 'https://vendor.example/?token=other'}, 422),
    ({'auth_header': 'Authorization\r\nInjected'}, 422), ({'auth_prefix': 'Bearer\n'}, 422),
    ({'company_param': 'company&secret'}, 422),
    ({'fields': {'company_age': [{'founded_date': ['date']}]}}, 400),
])
def test_public_api_invalid_paid_configuration_is_secret_free(client, patch, code):
    response = client.put('/api/reliability/sources/qcc', json=dict(mode='enabled', key=SECRET, **patch))
    assert response.status_code == code
    assert SECRET not in response.text
    assert not client.get('/api/reliability/sources').json()['sources']['qcc']['key_set']


def test_public_api_allows_enabled_key_without_url_but_blocks_collection(client, monkeypatch):
    from jobscope.reliability.sources import PaidClient
    monkeypatch.setattr(PaidClient, 'fetch', lambda *args: pytest.fail('not ready source must not call HTTP'))
    saved = client.put('/api/reliability/sources/qcc', json=dict(mode='enabled', key=SECRET)).json()
    assert saved['mode'] == 'enabled' and not saved['ready'] and '接口地址' in saved['unavailable_reason']
    result = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc'))
    assert result.status_code == 409
    assert client.app.state.repo.tasks() == []
    assert client.app.state.repo.find_company('甲公司') is None


def test_unknown_source_is_rejected_without_tasks(client):
    assert client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='unknown')).status_code == 400
    assert client.app.state.repo.tasks() == []


def test_credit_and_court_sources_stay_implemented_but_suspended(client):
    """2026-11-13 接线、2026-11-15 起按用户要求暂停入口：采集器在、状态可见、不可选择（409）。"""
    sources = client.get('/api/reliability/sources').json()['sources']
    for source in ('credit_china', 'court_records'):
        assert sources[source]['implemented'] and not sources[source]['ready']
        assert sources[source]['mode'] == 'enabled'
        assert sources[source]['status'] == 'needs_verification'
        assert '暂停' in sources[source]['unavailable_reason']
        blocked = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source=source))
        assert blocked.status_code == 409


@pytest.mark.parametrize('status', ['partial', 'unsupported', 'needs_login', 'needs_verification', 'failed'])
def test_manual_collect_records_final_task_even_without_signals(client, monkeypatch, status):
    from jobscope.reliability import collectors
    from jobscope.reliability.sources import SIGNAL_SOURCES
    # 本用例测任务收尾记录，不测暂停：临时摘掉信用中国的 suspended 标记。
    monkeypatch.delitem(SIGNAL_SOURCES['credit_china'], 'suspended')
    monkeypatch.setattr(collectors, 'collect', lambda *args, **kwargs: dict(status=status, message='来源结果说明', signals=[]))
    result = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='credit_china')).json()
    assert result['status'] == status and result['signals'] == []
    task = client.get('/api/tasks/' + result['task']['id']).json()['task']
    assert task['status'] == status and task['source'] == 'signal_credit_china' and task['count'] == 0
    assert task['updated_at'] and task['message'] == result['message']
    assert client.get('/api/reliability/sources').json()['sources']['credit_china']['last_run'] == task


def test_unexpected_collector_exception_is_finalized_and_secret_free(client, monkeypatch):
    from jobscope.reliability import paid
    enable_paid(client, monkeypatch)

    def fail(*args, **kwargs):
        raise RuntimeError('Authorization: Bearer ' + SECRET)

    monkeypatch.setattr(paid, 'collect', fail)
    response = client.post('/api/companies/甲公司/signals/collect?wait=true', json=dict(source='qcc'))
    assert response.status_code == 200 and response.json()['status'] == 'failed'
    assert response.json()['task']['status'] == 'failed' and response.json()['task']['count'] == 0
    assert SECRET not in response.text and SECRET not in client.get('/api/tasks').text
    assert SECRET not in client.get('/api/reliability/sources').text


def test_partial_persistence_count_is_honest_and_identity_credit_code_is_preserved(client, monkeypatch):
    from jobscope.reliability import collectors
    from jobscope.reliability.rubric import RULES
    from jobscope.reliability.sources import SIGNAL_SOURCES
    monkeypatch.delitem(SIGNAL_SOURCES['credit_china'], 'suspended')  # 测落库口径，不测暂停
    signal = dict(rule='company_age', dimension='stability', value={'years': 8}, unit=RULES['company_age'].unit,
                  source_class='official', url='https://example.com/company', observed_at='2018-01-01')
    monkeypatch.setattr(collectors, 'collect', lambda *args, **kwargs: dict(
        status='completed', message='读到信号', signals=[signal, {**signal, 'value': None}]))
    response = client.post('/api/companies/甲 公司/signals/collect?wait=true',
                           json=dict(source='credit_china', credit_code='91110000' + 'MA01ABCD7X')).json()
    assert response['status'] == 'partial' and response['task']['count'] == len(response['signals']) == 1
    entity = client.app.state.repo.find_company('甲公司', '91110000' + 'MA01ABCD7X')
    assert entity['id'] == response['signals'][0]['company_id']
    assert response['task']['query'] == entity['name']


def test_extract_without_a_model_skips_and_still_records_the_run(client):
    evidence = add_material(client)
    result = client.post('/api/companies/甲公司/signals/extract?wait=true', json=dict())
    assert result.status_code == 200
    body = result.json()
    assert body['status'] == 'skipped' and body['accepted'] == 0
    assert body['evidence'] == 1 and body['signals'] == [] and body['message']
    task = extract_tasks(client)[0]
    assert task['source'] == 'reliability_extract' and task['query'] == '甲公司'
    assert task['status'] == 'skipped' and task['count'] == 0 and task['message']
    assert evidence['id']


def test_extract_records_degraded_status_and_keeps_the_raw(client, monkeypatch):
    model_on(monkeypatch)
    mock_model(monkeypatch, '这家公司整体不错，员工评价也挺好')
    add_material(client)
    result = client.post('/api/companies/甲公司/signals/extract?wait=true', json=dict()).json()
    assert result['status'] == 'degraded' and result['accepted'] == 0 and result['signals'] == []
    task = extract_tasks(client)[0]
    assert task['status'] == 'degraded' and task['count'] == 0
    assert '这家公司整体不错' in task['raw'] and len(task['raw']) <= 4000


def test_extract_accepted_signal_carries_the_evidence_kind_source_class(client, monkeypatch, tmp_path):
    model_on(monkeypatch)
    disable_local_source(tmp_path)
    evidence = add_material(client)
    content = json.dumps(dict(signals=[dict(rule='disclosure_available', dimension='operations',
                                            value={'count': 3}, evidence_id=evidence['id'])]), ensure_ascii=False)
    mock_model(monkeypatch, content)
    result = client.post('/api/companies/甲公司/signals/extract?wait=true', json=dict()).json()
    assert result['status'] == 'completed' and result['accepted'] == 1
    saved = result['signals'][0]
    assert saved['rule'] == 'disclosure_available' and saved['value'] == {'count': 3}
    assert saved['evidence_id'] == evidence['id'] and saved['source_class'] == 'official'
    assert extract_tasks(client)[0]['status'] == 'completed'
    # 抽到的信号必须真的进得了报告：material 类只出文字不出数字。
    report = client.post('/api/companies/甲公司/reliability', json=dict()).json()
    operations = next(item for item in report['dimensions'] if item['dimension'] == 'operations')
    assert operations['findings'][0]['kind'] == 'material'
    assert operations['findings'][0]['score'] is None
    assert operations['findings'][0]['evidence_id'] == evidence['id']


def test_extract_returns_every_rejection_reason(client, monkeypatch):
    model_on(monkeypatch)
    evidence = add_material(client)
    content = json.dumps(dict(signals=[
        dict(rule='company_age', dimension='stability', value={'years': 5}, evidence_id='E-forged'),
        dict(rule='is_it_a_good_company', dimension='stability', value={'x': 1}, evidence_id=evidence['id']),
    ]), ensure_ascii=False)
    mock_model(monkeypatch, content)
    result = client.post('/api/companies/甲公司/signals/extract?wait=true', json=dict()).json()
    assert result['status'] == 'completed' and result['accepted'] == 0 and result['signals'] == []
    assert 'evidence_id' in result['message'] and '未注册' in result['message']


def test_extract_with_no_material_skips_without_calling_the_model(client, monkeypatch):
    model_on(monkeypatch)
    calls = []
    mock_model(monkeypatch, '{"signals":[]}', calls)
    result = client.post('/api/companies/甲公司/signals/extract?wait=true', json=dict()).json()
    assert result['status'] == 'skipped' and result['accepted'] == 0 and result['evidence'] == 0
    assert calls == [] and extract_tasks(client)[0]['status'] == 'skipped'


def test_every_persisted_finding_cites_evidence_and_material_has_no_number(client, tmp_path):
    disable_local_source(tmp_path)
    add_signal(tmp_path, 'company_age', {'years': 8}, 'E-' + 'a' * 24)
    add_signal(tmp_path, 'disclosure_available', {'count': 3}, 'E-' + 'b' * 24)
    add_signal(tmp_path, 'employee_review_sample', {'samples': 3, 'negative': 3}, 'E-' + 'c' * 24, 'employee')
    built = client.post('/api/companies/甲公司/reliability', json=dict())
    assert built.status_code == 200
    # 序列化结果里必须是 null，不能是 0 或字段消失。
    assert '"score":null' in built.text
    stored = client.get('/api/companies/甲公司/reliability').json()['report']
    for report in (built.json(), stored):
        items = findings_of(report)
        assert len(items) == 3
        assert all(item['evidence_id'] for item in items)
        assert {item['kind'] for item in items} == {'assessment', 'material'}
        assert [item['score'] for item in items if item['kind'] == 'material'] == [None, None]
        assert next(item['score'] for item in items if item['kind'] == 'assessment') is not None


def test_recompute_refreshes_local_coverage_through_the_api(client, tmp_path):
    """存了岗位的公司点「重新计算」：HTTP 响应带回自动刷新的本地统计，缺口不再是「尚无来源」。"""
    repo = Repository(tmp_path)
    for index in range(3):
        repo.save_job(dict(company='丙公司', title=f'后端工程师{index}', location='杭州',
                           salary=f'{15 + index}-{18 + index}K', description_status='complete',
                           description='负责服务端开发\n经验：3-5年\n学历：本科', source='boss', url=''), 'boss')
    for index in range(20):
        repo.save_job(dict(company='同城对照公司', title=f'工程师{index}', location='杭州',
                           salary=f'{20 + index % 5}-{25 + index % 5}K', description_status='listing',
                           description='列表摘要\n经验：3-5年\n学历：本科', source='boss', url=''), 'boss')
    report = client.post('/api/companies/丙公司/reliability', json=dict()).json()
    assert report['collection']['status'] == 'completed' and report['collection']['count'] >= 2
    assert report['score'] is not None
    pay = next(item for item in report['dimensions'] if item['dimension'] == 'pay')
    assert pay['score'] is not None and '尚无来源' not in ''.join(pay['missing'])


def test_compare_endpoint_lists_latest_snapshot_per_company(client, tmp_path):
    """横评候选列表：每家公司只带最新一份报告的概要；没算过的公司照实给 null，不伪造 0。"""
    disable_local_source(tmp_path)
    add_signal(tmp_path, 'company_age', {'years': 8}, 'E-' + 'a' * 24)
    client.post('/api/companies/甲公司/reliability', json=dict())
    rows = client.get('/api/reliability/compare?q=甲').json()['companies']
    assert [item['company'] for item in rows] == ['甲公司']
    # 顶层 confidence 是按权重算的维度覆盖度：只有稳定性（权重 0.22）出分，覆盖就是 0.22。
    # 年限 8 年按 2026-11-15 分带（5-10 年档）= 70 分。
    assert rows[0]['score'] == 70.0 and rows[0]['confidence'] == pytest.approx(0.22)
    assert rows[0]['computed_at']
    # 乙公司只登记过实体、从没算过：仍可作为候选列出，但分数与时间是 null。
    Repository(tmp_path).resolve_company('乙公司')
    # 岗位计数按实体口径归并：甲实体挂了别名「甲别称」，别名名下的岗位也计入甲。
    repo = Repository(tmp_path)
    repo.save_job(dict(company='甲公司', title='工程师', location='杭州', salary='15-18K',
                       description_status='listing', description='列表摘要', source='boss', url=''), 'boss')
    repo.save_job(dict(company='甲别称', title='审核员', location='杭州', salary='9-12K',
                       description_status='listing', description='列表摘要', source='boss', url=''), 'boss')
    repo.resolve_company('甲公司', aliases=['甲别称'])
    by_name = {item['company']: item for item in client.get('/api/reliability/compare').json()['companies']}
    assert by_name['乙公司']['score'] is None and by_name['乙公司']['computed_at'] is None
    assert by_name['乙公司']['jobs_count'] == 0
    assert by_name['甲公司']['jobs_count'] == 2
    # 读路径不写行：列表查询本身不产生新的 companies 记录（甲别称是岗位落库时合法登记的）。
    with Repository(tmp_path).connection() as conn:
        before = conn.execute('SELECT count(*) FROM companies').fetchone()[0]
    client.get('/api/reliability/compare')
    with Repository(tmp_path).connection() as conn:
        assert conn.execute('SELECT count(*) FROM companies').fetchone()[0] == before


def test_compare_layers_endpoint_reports_stratified_pay_and_mix(client, tmp_path):
    """companies 模式返回岗位分层概要：薪资对照按职类×经验×学历分层，样本不足的层照实标 gate。"""
    repo = Repository(tmp_path)

    def add_job(company, title, salary, description, index):
        repo.save_job(dict(company=company, title=title, location='杭州', salary=salary,
                           description_status='complete', description=description, source='boss',
                           url=f'https://jobs.example.com/l{index}'), 'boss')

    tech = '负责服务端开发\n经验：3-5年\n学历：本科'
    hr = '负责招聘\n经验：3-5年\n学历：本科'
    # 甲公司：3 条技术研发同层（够本公司闸门）+ 2 条人事（本公司不足 3 条）
    for index in range(3):
        add_job('甲公司', f'后端工程师{index}', f'{15 + index}-{18 + index}K', tech, index)
    for index in range(2):
        add_job('甲公司', f'招聘专员{index}', '9-12K', hr, 100 + index)
    # 同城同层对照：乙公司 10 条技术研发·3-5年·本科
    for index in range(10):
        add_job('乙公司', f'开发工程师{index}', f'{20 + index % 5}-{25 + index % 5}K', tech, 200 + index)
    rows = client.get('/api/reliability/compare?companies=甲公司|乙公司|丙公司').json()['companies']
    by = {row['company']: row for row in rows}
    assert by['甲公司']['city'] == '杭州' and by['甲公司']['total_jobs'] == 5
    assert {item['role']: item['jobs'] for item in by['甲公司']['mix']} == {'技术研发': 3, '人事与财务': 2}
    layers = {(item['role'], item['experience'], item['education']): item for item in by['甲公司']['layers']}
    tech_layer = layers[('技术研发', '3-5年', '本科')]
    # 同层同城池 = 甲 3 + 乙 10；两家闸门都过，中位数与比值给出。
    assert tech_layer['gate'] == 'pass' and tech_layer['company_jobs'] == 3 and tech_layer['city_jobs'] == 13
    assert tech_layer['ratio'] == round(tech_layer['company_median'] / tech_layer['city_median'], 3)
    hr_layer = layers[('人事与财务', '3-5年', '本科')]
    # 新闸门（本公司 ≥2、同城同层 ≥5）：本公司 2 条够数，但同城池只有这 2 条 → few_city，不出中位数。
    assert hr_layer['gate'] == 'few_city' and hr_layer['company_jobs'] == 2 and 'company_median' not in hr_layer
    # 没有岗位的公司照实返回空概要，不伪造任何数字。
    assert by['丙公司'] == dict(company='丙公司', city='', total_jobs=0, parseable=0, mix=[], layers=[])
    # 横评页「对比口径」下拉传更宽的入图门槛：同一层在 own_min=1/city_min=2 下过闸出中位数；
    # 只影响入图，不产生任何分数。越界参数被拒。
    loose = client.get('/api/reliability/compare?companies=甲公司&own_min=1&city_min=2').json()['companies'][0]
    loose_hr = next(item for item in loose['layers']
                    if (item['role'], item['experience'], item['education']) == ('人事与财务', '3-5年', '本科'))
    assert loose_hr['gate'] == 'pass' and loose_hr['company_median'] > 0
    assert client.get('/api/reliability/compare?companies=甲公司&own_min=11').status_code == 422

# ── 主体确认端点（2026-12-04）：名字是搜索词，信用代码是身份 ─────────────────────

IDENTITY_CODE = '91' + '440300' + 'MA5F' + '3A3A' + 'XC'


def test_confirm_identity_binds_code_and_reports_state(client):
    missing = client.get('/api/companies/甲公司/identity')
    assert missing.status_code == 200 and missing.json() is None, '拼错的名字不写库'
    bad = client.post('/api/companies/甲公司/identity', json=dict(credit_code='短码'))
    assert bad.status_code == 422
    ok = client.post('/api/companies/甲公司/identity', json=dict(credit_code=IDENTITY_CODE))
    assert ok.status_code == 200
    body = ok.json()
    assert body['state'] == 'confirmed' and body['entity']['credit_code'] == IDENTITY_CODE
    state = client.get('/api/companies/甲公司/identity').json()
    assert state['state'] == 'confirmed'


def test_confirm_identity_refuses_different_existing_code(client):
    client.post('/api/companies/甲公司/identity', json=dict(credit_code=IDENTITY_CODE))
    other = '91' + '420100' + 'MA5F' + '3B3B' + 'XD'
    again = client.post('/api/companies/甲公司/identity', json=dict(credit_code=other))
    assert again.status_code == 422
    assert '不同' in again.json()['detail']
    # 原绑定不被覆盖。
    state = client.get('/api/companies/甲公司/identity').json()
    assert state['entity']['credit_code'] == IDENTITY_CODE


# ── 确认断链修复（2026-12-09）：确认时登记搜索词别名，解析按名/别名命中已绑码实体 ──
# 实测踩过：快查确认绑在工商全名实体上，岗位侧公司字段是简称（「浙江优尼家杭州分公司」），
# resolve/find 都按名另开裸名实体——采集闸门永远报「主体尚未确认」，报告也读不到已采信号。

BRANCH_FULL = '浙江优尼家智能科技有限公司杭州分公司'
BRANCH_SHORT = '浙江优尼家杭州分公司'
BRANCH_CODE = '91' + '330100' + 'MAEJ' + '1PYC' + '8E'


def test_confirm_identity_records_search_keyword_and_short_name_resolves(client, tmp_path):
    ok = client.post(f'/api/companies/{BRANCH_FULL}/identity',
                     json=dict(credit_code=BRANCH_CODE, search_keyword=BRANCH_SHORT))
    assert ok.status_code == 200
    # 状态查询（identity_state 本就按名/别名全库匹配）确认别名可查。
    state = client.get(f'/api/companies/{BRANCH_SHORT}/identity').json()
    assert state['state'] == 'confirmed' and state['entity']['credit_code'] == BRANCH_CODE
    repo = Repository(tmp_path)
    with repo.connection() as conn:
        before = conn.execute('SELECT count(*) FROM companies').fetchone()[0]
    entity = repo.resolve_company(BRANCH_SHORT)  # 岗位采集的写路径：不再另开裸名实体
    assert entity['credit_code'] == BRANCH_CODE and entity['name'] == BRANCH_FULL
    assert repo.find_company(BRANCH_SHORT)['id'] == entity['id']  # 读报告同口径
    with repo.connection() as conn:
        assert conn.execute('SELECT count(*) FROM companies').fetchone()[0] == before


def test_resolve_prefers_confirmed_entity_when_bare_row_shadows_it(tmp_path):
    """确认前按搜索词落过的裸名行不能抢走解析：已绑码实体优先，读写两侧同一实体。"""
    repo = Repository(tmp_path)
    repo.resolve_company(BRANCH_SHORT)  # 确认前岗位采集落的裸名实体
    repo.confirm_identity(BRANCH_FULL, BRANCH_CODE, search_keyword=BRANCH_SHORT)
    entity = repo.resolve_company(BRANCH_SHORT)
    assert entity['credit_code'] == BRANCH_CODE and entity['name'] == BRANCH_FULL
    assert repo.find_company(BRANCH_SHORT)['id'] == entity['id']


def test_confirm_identity_refuses_other_code_via_keyword_alias(client):
    """搜索词别名也受同名不同码保护：已解析到已绑码实体的名字不能再绑另一个码。"""
    client.post(f'/api/companies/{BRANCH_FULL}/identity',
                json=dict(credit_code=BRANCH_CODE, search_keyword=BRANCH_SHORT))
    other = '91' + '420100' + 'MA5F' + '3B3B' + 'XD'
    again = client.post(f'/api/companies/{BRANCH_SHORT}/identity', json=dict(credit_code=other))
    assert again.status_code == 422 and '不同' in again.json()['detail']
    state = client.get(f'/api/companies/{BRANCH_SHORT}/identity').json()
    assert state['entity']['credit_code'] == BRANCH_CODE


# ── 专利申请人确认（2026-12-10）：分公司专利常登记在母公司等关联主体名下 ────────────

def test_patent_applicants_roundtrip_and_replacement(client):
    """确认主体后登记关联申请人：短名可登记、整表替换、可清空，落库进实体。"""
    client.post(f'/api/companies/{BRANCH_FULL}/identity',
                json=dict(credit_code=BRANCH_CODE, search_keyword=BRANCH_SHORT))
    ok = client.post(f'/api/companies/{BRANCH_SHORT}/patent-applicants',
                     json=dict(names=['浙江优尼家智能科技有限公司']))
    assert ok.status_code == 200
    assert ok.json()['patent_applicants'] == ['浙江优尼家智能科技有限公司']
    # 整表替换：第二次给不同清单，旧的被顶掉；含引号的输入被清洗。
    again = client.post(f'/api/companies/{BRANCH_FULL}/patent-applicants',
                        json=dict(names=['浙江优尼家智能科技有限公司', '优尼家控股"有限公司', '']))
    assert again.status_code == 200
    assert again.json()['patent_applicants'] == ['浙江优尼家智能科技有限公司', '优尼家控股有限公司']
    # 身份态读取（按别名解析到同一实体）能看到已登记清单。
    state = client.get(f'/api/companies/{BRANCH_SHORT}/identity').json()
    assert state['entity']['patent_applicants'] == ['浙江优尼家智能科技有限公司', '优尼家控股有限公司']
    # 清空：空数组合法（仅按登记名检索）。
    cleared = client.post(f'/api/companies/{BRANCH_SHORT}/patent-applicants', json=dict(names=[]))
    assert cleared.status_code == 200 and cleared.json()['patent_applicants'] == []


def test_patent_applicants_refuses_unconfirmed_entity(client):
    """主体未确认（未绑码）：拒绝登记，专利归属不做无证据推断。"""
    refused = client.post('/api/companies/某未确认公司/patent-applicants',
                          json=dict(names=['某母公司']))
    assert refused.status_code == 422 and '主体尚未确认' in refused.json()['detail']


def test_patent_applicants_over_limit_rejected(client):
    client.post(f'/api/companies/{BRANCH_FULL}/identity', json=dict(credit_code=BRANCH_CODE))
    too_many = client.post(f'/api/companies/{BRANCH_FULL}/patent-applicants',
                           json=dict(names=[f'关联主体{i}有限公司' for i in range(6)]))
    assert too_many.status_code == 422


# ── 默认后台执行（2026-12-11 D3）：单来源采集 / 抽取不再在请求线程里同步跑完 ──

def _queued(client, path, payload):
    """端点立即返回 {task, queued}；这里轮询到终态，返回 (立即拿到的任务, 最终任务)。"""
    import time
    body = client.post(path, json=payload).json()
    assert body['queued'] is True and body['task']['status'] == 'running'
    for _ in range(400):
        task = client.get(f"/api/tasks/{body['task']['id']}").json()['task']
        if task['status'] != 'running':
            return body['task'], task
        time.sleep(0.02)
    raise AssertionError('后台任务没有到达终态')


def test_single_source_actions_run_in_background_by_default(client, monkeypatch):
    """校验仍在请求内同步完成（400/409/422：不建任务、不起线程）；合法请求立即拿到 running
    任务，worker 把它推进到终态；产物与 wait 模式一致（同一条 collect_source 管线）。"""
    with monkeypatch.context() as patch:
        def forbidden(*args, **kwargs):
            raise AssertionError('校验失败不该起线程')
        patch.setattr('jobscope.api_reliability.threading.Thread', forbidden)
        assert client.post('/api/companies/甲公司/signals/collect', json=dict(source='not_a_source')).status_code == 400
        assert client.post('/api/companies/甲公司/signals/collect', json=dict(source='gsxt')).status_code == 409
        assert client.post('/api/companies/%20/signals/collect', json=dict(source='jobscope_jobs')).status_code == 422
        assert client.post('/api/companies/%20/signals/extract', json=dict()).status_code == 422
    assert client.app.state.repo.tasks() == []

    initial, final = _queued(client, '/api/companies/乙公司/signals/collect', dict(source='jobscope_jobs'))
    assert final['status'] == 'completed' and final['count'] == 3 and final['id'] == initial['id']
    synced = client.post('/api/companies/丙公司/signals/collect?wait=true', json=dict(source='jobscope_jobs')).json()
    assert synced['task']['count'] == final['count'] and synced['task']['source'] == final['source']
    assert 'queued' not in synced  # wait 模式同步返回完整结果，不带排队标记


def test_endpoint_returns_before_slow_work_finishes(client, monkeypatch):
    """接口立即返回：慢来源（浏览器 / 模型 4~127 秒）不再让请求线程干等。"""
    import time
    from jobscope.reliability import collection
    original = collection.collect_source

    def slow(*args, **kwargs):
        time.sleep(0.6)
        return original(*args, **kwargs)
    monkeypatch.setattr(collection, 'collect_source', slow)
    started = time.perf_counter()
    body = client.post('/api/companies/甲公司/signals/collect', json=dict(source='jobscope_jobs')).json()
    assert time.perf_counter() - started < 0.4 and body['queued'] is True
    for _ in range(200):
        task = client.get(f"/api/tasks/{body['task']['id']}").json()['task']
        if task['status'] != 'running':
            break
        time.sleep(0.02)
    assert task['status'] == 'completed'


def test_background_actions_see_the_model_bound_in_settings(client, monkeypatch):
    """worker 线程读的是设置中心的渠道（不是请求上下文）：否则后台路径上的 AI 行业判断与
    材料抽取恒为「未配置模型，跳过」（与 D1 同类）。"""
    def post(self, url, **kwargs):
        if isinstance(self, TestClient):
            return REAL_POST(self, url, **kwargs)
        user = kwargs['json']['messages'][-1]['content']
        body = {'signals': []} if '"rules"' in user else dict(
            industry='通信设备', trend='上行', summary='需求保持增长。', basis='依据已存材料。')
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {
            'content': json.dumps(body, ensure_ascii=False)}}]}, request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx.Client, 'post', post)
    assert client.put('/api/settings/models', json={'llm': dict(
        mode='remote', url='https://fixture.example/v1', model='fixture', protocol='openai')}).status_code == 200
    _initial, industry = _queued(client, '/api/companies/甲公司/signals/collect', dict(source='llm_industry'))
    assert industry['status'] == 'completed' and industry['count'] == 1
    add_material(client)
    _initial, extracted = _queued(client, '/api/companies/甲公司/signals/extract', dict())
    assert extracted['status'] == 'completed' and extracted['kind'] == 'reliability_extract'


def test_background_failure_finalizes_the_task(client, monkeypatch):
    """worker 里的未预期异常也把任务收尾成 failed，不留永远「采集中」的僵尸。"""
    from jobscope.reliability import collection

    def boom(*args, **kwargs):
        raise RuntimeError('采集器炸了')
    monkeypatch.setattr(collection, 'collect_source', boom)
    _initial, final = _queued(client, '/api/companies/甲公司/signals/collect', dict(source='jobscope_jobs'))
    assert final['status'] == 'failed' and '采集或抽取未完成' in final['message']
    assert '采集器炸了' not in final['message']  # 异常原文不进任务记录
