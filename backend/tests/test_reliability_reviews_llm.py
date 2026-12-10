"""AI 舆情提炼的机制测试：模型只判断方向，分数折算与护栏全在代码里（仿 llm_industry 套路）。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest

from jobscope.reliability import reviews_llm
from jobscope.reliability.limits import MIN_SENTIMENT_SAMPLES

REVIEWS = [dict(title=f'甲公司评价{i}', kind='web_review',
                text=f'员工评价{i}：办公环境不错，加班有加班费，管理比较扁平，节奏偏快。')
           for i in range(1, 9)]


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv('JOBSCOPE_LLM_URL', 'https://example.com/v1/chat/completions')
    monkeypatch.setenv('JOBSCOPE_LLM_MODEL', 'test')


def reply(monkeypatch, content):
    def post(self, url, **kwargs):
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}]},
                              request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx.Client, 'post', post)


def judgment(direction='正面', samples=8, summary='多数评价提到环境与加班费，少数提到节奏偏快。',
             basis='依据8条评价材料：5条偏正面（环境/加班费），3条中性（节奏）。'):
    return json.dumps({'direction': direction, 'samples': samples, 'summary': summary,
                       'basis': basis}, ensure_ascii=False)


@pytest.mark.parametrize('direction,number', [('正面', 1), ('中性', 0), ('负面', -1)])
def test_three_directions_map_to_one_signal(monkeypatch, direction, number):
    reply(monkeypatch, judgment(direction=direction))
    outcome = reviews_llm.collect('甲公司', REVIEWS)
    assert outcome['status'] == 'completed'
    [signal] = outcome['signals']
    assert signal['rule'] == 'employee_sentiment_llm'
    assert signal['value']['direction'] == number
    assert signal['source_class'] == 'llm' and signal['dimension'] == 'people'
    assert direction in signal['text'] and '模型判断，非实时数据' in signal['text']


def test_reported_samples_are_capped_by_the_actual_material_count(monkeypatch):
    """模型夸大有效样本时按材料数取小：样本数是 scorer 闸门的输入，宁少勿多。"""
    reply(monkeypatch, judgment(direction='负面', samples=99))
    outcome = reviews_llm.collect('甲公司', REVIEWS)
    [signal] = outcome['signals']
    assert signal['value']['samples'] == len(REVIEWS)


def test_below_the_sample_gate_skips_without_a_model_call(monkeypatch):
    """样本不足直接 skipped，不起模型调用：几条匿名评价凑不出方向，省下这笔额度。"""
    calls = []

    def post(self, url, **kwargs):
        calls.append(url)
        return httpx.Response(200, json={'choices': [{'message': {'content': judgment()}}]},
                              request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx.Client, 'post', post)
    outcome = reviews_llm.collect('甲公司', REVIEWS[:MIN_SENTIMENT_SAMPLES - 1])
    assert outcome['status'] == 'skipped' and outcome['signals'] == [] and calls == []
    assert '样本闸门' in outcome['message']


def test_without_a_model_the_run_is_skipped_not_failed(monkeypatch):
    monkeypatch.delenv('JOBSCOPE_LLM_URL', raising=False)
    outcome = reviews_llm.collect('甲公司', REVIEWS)
    assert outcome['status'] == 'skipped' and outcome['signals'] == []


def test_transport_errors_return_failed_without_raising(monkeypatch):
    def boom(self, url, **kwargs):
        raise httpx.ConnectError('refused')
    monkeypatch.setattr(httpx.Client, 'post', boom)
    outcome = reviews_llm.collect('甲公司', REVIEWS)
    assert outcome['status'] == 'failed' and outcome['signals'] == []


def test_unparseable_output_is_degraded_with_raw_kept(monkeypatch):
    reply(monkeypatch, '这不是 JSON，只是聊天。')
    outcome = reviews_llm.collect('甲公司', REVIEWS)
    assert outcome['status'] == 'degraded' and outcome['signals'] == []
    assert '这不是 JSON' in outcome['raw']


def test_unknown_direction_word_is_rejected(monkeypatch):
    reply(monkeypatch, judgment(direction='很好'))
    outcome = reviews_llm.collect('甲公司', REVIEWS)
    assert outcome['status'] == 'degraded' and outcome['signals'] == []


def test_banned_word_in_the_summary_voids_the_whole_judgment(monkeypatch):
    """提炼文字命中禁用词＝把匿名评价升级成商誉断言：整条作废，绝不截掉词以后照用。"""
    reply(monkeypatch, judgment(summary='多数员工反映公司存在欠薪问题。'))
    outcome = reviews_llm.collect('甲公司', REVIEWS)
    assert outcome['status'] == 'degraded' and outcome['signals'] == []
    assert '禁用词' in outcome['message']


def test_blank_reviews_do_not_count_toward_the_gate(monkeypatch, tmp_path):
    outcome = reviews_llm.collect('甲公司', [dict(title='空', kind='web_review', text='  ')] * 8)
    assert outcome['status'] == 'skipped'
