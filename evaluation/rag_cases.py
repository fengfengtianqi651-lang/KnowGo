"""evaluation/rag_cases.py —— RAG 检索评测集（标注 query → 期望命中的原文要点）

语料：data/documents/destinations/xiao.md（西安攻略，2206 字，切分后 3 个父块 / 18 个子块）。
每条用例给出 gold 关键词：返回文档正文里出现任一关键词即算命中。
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class RagCase(BaseModel):
    """单条 RAG 检索评测用例（强类型，字段写错导入期即报错）。"""

    model_config = ConfigDict(extra="forbid")

    query: str
    gold: list[str] = Field(description="返回文档正文里出现任一关键词即算命中")
    note: str = ""


RAG_CASES: list[RagCase] = [
    RagCase(query="兵马俑门票多少钱", gold=["120元", "90元"], note="兵马俑门票价格"),
    RagCase(query="西安最佳旅游季节是什么时候", gold=["3-5月", "9-11月"], note="最佳旅游季节"),
    RagCase(query="大雁塔登塔要多少钱", gold=["大雁塔登塔", "登塔：50"], note="大雁塔门票"),
    RagCase(query="西安城墙租自行车多少钱", gold=["45 元/2 小时", "45元/2小时"], note="城墙骑行价格"),
    RagCase(query="陕西历史博物馆怎么预约", gold=["提前 7 天预约", "周一闭馆"], note="陕历博预约"),
    RagCase(query="西安有哪些必吃美食", gold=["肉夹馍", "羊肉泡馍"], note="必吃美食"),
    RagCase(query="华清宫晚上有什么演出", gold=["长恨歌"], note="长恨歌演出"),
    RagCase(query="西安地铁票价多少钱", gold=["2-7 元", "2-7元"], note="地铁票价"),
    RagCase(query="西安4日游怎么安排", gold=["Day 1", "4日游经典行程"], note="4日游行程"),
    RagCase(query="去西安玩4天人均花费大概多少", gold=["1800 元", "1800元"], note="人均花费"),
    RagCase(query="西安住宿推荐住哪个区域", gold=["钟鼓楼/回民街区域", "小寨/大雁塔区域"], note="住宿区域"),
    RagCase(query="大雁塔音乐喷泉几点开始", gold=["20:30"], note="喷泉时间"),
    RagCase(query="西安城墙一圈多少公里", gold=["13.74"], note="城墙周长"),
    RagCase(query="葫芦头泡馍推荐哪家", gold=["春发生"], note="葫芦头泡馍"),
    RagCase(query="西安出租车起步价多少", gold=["起步价 9 元", "起步价9元"], note="出租车起步价"),
    RagCase(query="西安夏天旅游要注意什么", gold=["防晒"], note="夏季提示"),
    RagCase(query="洒金桥是个什么地方", gold=["洒金桥"], note="洒金桥美食街"),
    RagCase(query="钟楼鼓楼套票多少钱", gold=["套票 50 元", "套票50元"], note="钟鼓楼套票"),
    RagCase(query="西安哪里能吃到地道美食", gold=["洒金桥", "永兴坊"], note="地道美食街区"),
    RagCase(query="大唐芙蓉园门票价格", gold=["大唐芙蓉园：120 元", "大唐芙蓉园：120元"], note="大唐芙蓉园门票"),
]
