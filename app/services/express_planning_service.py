# 自动确认快速通道
# 直接走完全流程，跳过多轮对话状态机，减少等待；手动模式依旧走原有状态机
from datetime import datetime, timedelta
import asyncio
import json

from pydantic import BaseModel, Field
from langchain_community.chat_models import ChatTongyi

from app.core.events import ROLE_ASSISTANT, make_event
from app.core.intent import detect_intent
from app.config import settings
from app.utils.logger import app_logger

# 数字字符集，给后面提取数字用
_DIGITS = "0123456789"

def _to_float(value, default: float = 0.0) -> float:
    # 转浮点数，防报错，炸了就返回默认值
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

def _number_before(text: str, unit: str) -> float:
    # 拿到单位前面紧跟着的数字，找不到就返回0
    if unit not in (text or ""):
        return 0.0
    # 按单位切一刀，只看前面那一段
    head = text.split(unit, 1)[0].rstrip()
    i = len(head)
    # 倒着往前扫，把连续数字+小数点抓出来
    while i > 0 and head[i - 1] in _DIGITS + ".":
        i -= 1
    return _to_float(head[i:])

def _hit_auto_confirm(content: str) -> bool:
    # 意图检测，看用户有没有说自动确认
    return detect_intent(content).auto_confirm

# 用户出行需求的结构化实体，方便后面传给规划模块
class ExpressRequirement(BaseModel):
    departure_city: str = Field(description="出发城市，空了就是没填")
    destination: str = Field(description="目的地，多个城市用顿号隔开")
    departure_date: str = Field(description="出发日期，统一输出 YYYY-MM-DD")
    travel_days: int = Field(default=3, description="玩几天，默认3天")
    adult_count: int = Field(default=2, description="成人数量，默认2个人")
    children_count: int = Field(default=0, description="小孩数量，默认0")
    budget_max: float = Field(default=0, description="人均预算上限，0=不设上限")
    auto_confirm: bool = Field(description="要不要全程自动往下走，不用用户点确认")
    transport_types: list[str] = Field(
        default_factory=list,
        description="交通方式：flight/train/driving"
    )
    food_preferences: list[str] = Field(
        default_factory=list,
        description="吃的偏好：specialty/chain/local"
    )
    accommodation_types: list[str] = Field(
        default_factory=list,
        description="住宿类型：star_hotel/economy_hotel/hostel/youth_hostel"
    )
    travel_styles: list[str] = Field(
        default_factory=list,
        description="游玩风格：relaxation/culture/adventure/food"
    )

# 给大模型的提取提示词，约束好解析规则
_EXTRACT_PROMPT = (
    "从用户旅行清单提取结构化字段。今天日期：{today}\n"
    "1. 相对日期转为YYYY-MM-DD标准格式\n"
    "2. 枚举值严格按给定内容填写，未提及的列表留空\n"
    "3. 多目的地全部保留，不要自动剔除\n"
    "4. 只有出现「全程交给AI自动确认」，auto_confirm才为true\n\n"
    "需求清单：\n{content}"
)

async def extract_requirement(content: str) -> ExpressRequirement:
    # 一次性调用大模型，把用户大白话转成上面这个结构化对象
    llm = ChatTongyi(
        model=settings.qwen_model_name,
        api_key=settings.dashscope_api_key,
        temperature=0,  # 温度拉0，结果稳定，不瞎发挥
    )
    # 绑定结构化输出，让模型直接按Schema返回
    structured = llm.with_structured_output(ExpressRequirement)
    result: ExpressRequirement = await structured.ainvoke(
        _EXTRACT_PROMPT.format(
            content=content,
            today=datetime.now().strftime("%Y-%m-%d"),
        )
    )
    # 打日志，方便出问题的时候排查用户提取出来的需求
    app_logger.info(
        f"[express] 需求提取: dest={result.destination} date={result.departure_date} "
        f"days={result.travel_days} auto={result.auto_confirm} "
        f"transport={result.transport_types} food={result.food_preferences}"
    )
    return result

async def try_express_planning(user_id: str, content: str, stream) -> ExpressRequirement | None:
    # 快速通道入口，在这里做分流
    # 第一层粗筛：没命中关键词，直接走人，不调LLM省钱
    if not _hit_auto_confirm(content):
        return None

    # 第二层复核：就算关键词命中，也要让LLM确认一遍，防止误触发
    req = await extract_requirement(content)
    # 出发城市没拿到 或者 用户没开自动确认，都切回正常对话流程
    if not req.departure_city or not req.auto_confirm:
        app_logger.info("[express] 校验不通过，切回正常对话流程")
        return None

    # 走到这里，代表正式进入快速规划链路
    app_logger.info(
        f"[express] 进入快速通道: {req.destination or '(无目的地，AI自动选定)'} "
        f"{req.departure_date} {req.travel_days}天"
    )
    return req


# 自动选目的地
class DestinationPick(BaseModel):
    # LLM结构化返回模型，替代之前用竖线分割字符串的方案，避免解析翻车
    city: str = Field(description='目的地城市名，如"杭州"；只写城市，不带省份、不带"市"字')
    reason: str = Field(description="推荐理由，40 字以内，说明为什么匹配这次出行")


_PICK_DEST_PROMPT = (
    "你是目的地推荐专家。用户信息：从 {departure_city} 出发，{departure_date} 出行 "
    "{travel_days} 天，{people} 人，人均预算≤{budget}元，交通方式：{transport}，"
    "旅行风格：{styles}。\n"
    "从国内真实城市中选出最匹配的一个目的地。要求：\n"
    "1. 从出发地乘所选交通方式可达（高铁优先 5 小时内）\n"
    "2. 匹配{season}的季节特征与旅行风格（如 culture→历史人文名城，food→美食之都）\n"
    "3. 按 schema 填写 city 与 reason 两个字段，不要输出多余文字"
)


async def _pick_destination(req: ExpressRequirement) -> DestinationPick | None:
    # 用户没填目的地时，调用大模型选城市，返回结构化结果，解析失败返回None
    # 根据出发月份判断季节
    season = {"3": "春季", "4": "春季", "5": "春季", "6": "夏季", "7": "夏季", "8": "夏季",
              "9": "秋季", "10": "秋季", "11": "秋季", "12": "冬季", "1": "冬季", "2": "冬季"}.get(
        req.departure_date[5:7], "")

    # 初始化通义模型，低温度保证结果稳定
    llm = ChatTongyi(
        model=settings.qwen_model_name,
        api_key=settings.dashscope_api_key,
        temperature=0.3,
    )

    # 填充prompt变量
    prompt = _PICK_DEST_PROMPT.format(
        departure_city=req.departure_city, departure_date=req.departure_date,
        travel_days=req.travel_days,
        people=f"{req.adult_count}成人{req.children_count}儿童",
        budget=req.budget_max or "不限", transport="/".join(req.transport_types) or "高铁",
        styles="、".join(req.travel_styles) or "不限", season=season,
    )

    # 绑定Pydantic模型，强制输出结构化数据
    structured = llm.with_structured_output(DestinationPick)

    try:
        picked: DestinationPick = await structured.ainvoke(prompt)
    except Exception:
        app_logger.warning("[express] 目的地自动选定失败：模型未给出合规结构", exc_info=True)
        return None

    city = (picked.city or "").strip()
    # 简单校验城市字段，防止模型瞎写一堆附加信息
    if not city or len(city) > 10:
        app_logger.warning(f"[express] 目的地自动选定不合规: city={picked.city!r}")
        return None

    picked.city = city
    app_logger.info(f"[express] 自动选定目的地: {city}（{picked.reason}）")
    return picked

# ============== 步骤 2：并行数据收集 ==============
def _iata(city: str) -> str:
    # 城市名转机场三字码，查航班接口必须用这个码
    # 找不到匹配就返回空字符串；码表单独维护，和票价那边的城市码不是一套
    from app.tools.mcp_tools import _CITY_AIRPORT
    name = (city or "").strip()
    if not name:
        return ""
    # 去掉末尾的市/地区/自治州，方便匹配简写key
    for suffix in ("市", "地区", "自治州"):
        if name.endswith(suffix) and len(name) > len(suffix):
            name = name[: -len(suffix)]
            break
    return _CITY_AIRPORT.get(name, "")

# ============== 多目的地路段构造 ==============
# 目的地支持的分隔符：中英文逗号、顿号
_CITY_DELIMS = "，,、"

def _split_cities(destination: str) -> list[str]:
    # 把目的地字符串切开，转成城市列表，去重、保持原来顺序
    if not destination:
        return []
    flat = destination
    # 所有分隔符统一替换成空格，再split拆分
    for ch in _CITY_DELIMS:
        flat = flat.replace(ch, " ")
    out: list[str] = []
    for city in flat.split():
        if city not in out:
            out.append(city)
    return out

def ordered_play_cities(departure: str, destination: str) -> list[str]:
    # 生成游玩、住宿节点顺序
    # 只有出发地本身在目的地列表里，才放在最前面，不然不带出发地
    # 最终这个序列就是我们所有住宿站点
    cities = _split_cities(destination)
    dep = (departure or "").strip()
    # 出发地在列表里就插到头部，再拼上原始目的地
    ordered = (([dep] if dep and dep in cities else []) + cities)
    out: list[str] = []
    for c in ordered:
        if c and c not in out:
            out.append(c)
    return out

def _plan_cities(req: ExpressRequirement) -> list[str]:
    # 快速通道拿游玩城市序列，和住宿站点逻辑保持一致，不要两套口径
    return ordered_play_cities(req.departure_city, req.destination)

def _build_legs(departure: str, cities: list[str]) -> list[tuple[str, str]]:
    # 拼出所有需要查的交通路段：出发→第一站、城际转场、最后一站返程回出发地
    # 相邻城市一样就跳过，避免生成【北京→北京】这种无效请求
    if not cities:
        return []
    # 路线：出发地 + 目的地列表 + 返程回到出发地（出发地为空就不加返程）
    route = [departure] + cities + ([departure] if departure else [])
    return [(a, b) for a, b in zip(route[:-1], route[1:]) if a != b]

def _stay_nights(days: int, stations: int) -> list[int]:
    # 住宿晚数分配：全部站点一起摊分总天数，余数优先给排在前面的城市
    # 允许某一站分到0晚，数组总和一定等于传入的days
    if stations <= 0 or days <= 0:
        return []
    per, rem = divmod(days, stations)
    return [per + (1 if i < rem else 0) for i in range(stations)]


async def _collect_context(req: ExpressRequirement, stream) -> dict:
    """
    并行拉取快速通道需要的所有外部数据
    分段查询交通，每个城市单独查酒店、天气；单个接口报错只降级，不中断整体流程
    多目的地场景：去程、城际中转、返程分开查询；每个城市酒店天气独立请求，互不影响
    """
    # 导入MCP工具集合：航班、火车、酒店、天气查询工具
    from app.tools.mcp_tools import (
        _CITY_IATA, flight_price_args, get_flight_tools, get_train_tools,
        get_hotel_tools, get_weather_tools,
    )

    # 推送给前端的提示消息，告诉用户正在查询数据
    stream.push(make_event(ROLE_ASSISTANT, "⚡ 已锁定需求，正在并行查询交通、酒店与天气…\n"))

    # 预先加载各类MCP查询工具实例
    flight_tools = await get_flight_tools()
    train_tools = await get_train_tools()
    hotel_tools = await get_hotel_tools()
    weather_tools = await get_weather_tools()

    # 生成游玩城市列表和交通路段
    # 单目的地：cities=[目标城市], legs=[出发地→目的地]
    # 多目的地：自动生成多段交通，出发地也可以作为游玩城市
    cities = _plan_cities(req)
    legs = _build_legs(req.departure_city, cities)
    app_logger.info(f"[express] 路段规划: cities={cities} legs={legs}")

    async def _safe(name: str, tool, kwargs: dict) -> str:
        # 工具查询包装函数，做异常兜底，单点失败不打断整体并行任务
        if tool is None:
            # 找不到目标工具时打警告日志，直接返回空字符串
            # 旧版本这里静默返回，日志看不出为什么查不到数据
            app_logger.warning(f"[express] {name} 未定位到工具，本次查询跳过（检查 _first 关键词）")
            return ""
        try:
            raw = await tool.ainvoke(kwargs)
            # MCP返回是block列表，提取里面的文本内容拼接
            if isinstance(raw, list):
                return "\n".join(
                    b.get("text", "") for b in raw if isinstance(b, dict)
                )
            return str(raw)
        except Exception as e:
            # 查询抛出异常，记录警告日志，返回空串降级
            app_logger.warning(f"[express] {name} 查询失败降级: {e}")
            return ""

    def _first(tools, keyword: str):
        # 在工具列表里，按关键词匹配，返回第一个命中的工具
        # 关键词和工具名称全部转小写再对比，修复大小写不匹配导致找不到工具的bug
        # 之前只把工具名转小写，关键词不变，航班工具永远匹配失败
        key = keyword.lower()
        for t in tools:
            if key in t.name.lower():
                return t
        return None

    # 存放所有并行任务，key标记任务类型+序号，例如train_0 flight_1
    jobs = {}

    # 复用状态机里的日期计算逻辑，确定每一段交通的查询日期
    # 去程=出发当天，城际转场=到达下一城市首日，返程=行程最后一天
    from app.core.middleware import _leg_query_date
    _leg_state = {
        "user_requirement": {"departure_city": req.departure_city,
                             "departure_date": req.departure_date,
                             "travel_days": req.travel_days},
        "selected_destination": req.destination,
    }
    _leg_names = [f"{a}→{b}" for a, b in legs]
    leg_dates = [_leg_query_date(_leg_state, _leg_names, i) or req.departure_date
                 for i in range(len(legs))]

    # 高铁查询：遍历每一段路程，生成异步任务
    if "train" in req.transport_types:
        t = _first(train_tools, "get-tickets")
        for i, (src, dst) in enumerate(legs):
            jobs[f"train_{i}"] = _safe(f"高铁{i}", t, {
                "date": leg_dates[i], "fromStation": src, "toStation": dst,
            })

    # 航班查询：同时拉取航班时刻表+票价两套接口
    if "flight" in req.transport_types:
        t = _first(flight_tools, "searchFlightsByDepArr")
        # 时刻表接口拿航班动态，另一个接口单独拿票价，两个并发执行
        pt = _first(flight_tools, "getFlightPriceByCities")
        for i, (src, dst) in enumerate(legs):
            dep, arr = _iata(src), _iata(dst)   # 航班时刻表使用机场三字码
            if not (dep and arr):
                # 城市不在机场码表，直接跳过该段航班查询并写日志
                # 旧代码会直接传入空码，日志看不出是城市不支持还是无航班
                missing = "、".join(c for c, code in ((src, dep), (dst, arr)) if not code)
                app_logger.warning(
                    f"[express] 航班段 {src}→{dst} 跳过：{missing} 不在 _CITY_AIRPORT 表里"
                    f"（searchFlightsByDepArr 要机场三字码，不收城市名）"
                )
                continue
            # 加入航班查询任务
            jobs[f"flight_{i}"] = _safe(f"航班{i}", t, {
                "date": leg_dates[i], "depcity": dep, "arrcity": arr,
            })
            if pt is not None:
                # 票价接口使用城市IATA码，和上面机场三字码不是同一套，不要混用
                cdep, carr = _CITY_IATA.get(src), _CITY_IATA.get(dst)
                if cdep and carr:
                    jobs[f"flightprice_{i}"] = _safe(
                        f"航班价{i}", pt, flight_price_args(pt, leg_dates[i], cdep, carr))
                else:
                    app_logger.info(
                        f"[express] 航班价 {src}→{dst} 跳过：城市码缺失（{cdep}/{carr}）"
                    )

    # 酒店、天气按城市单独查询
    # 计算每个城市要住几晚，多城场景分摊住宿天数，避免旧逻辑重复统计住宿晚数
    nights_by_city = _stay_nights(req.travel_days, len(cities))
    try:
        start = datetime.fromisoformat(req.departure_date[:10])
    except ValueError:
        # 日期解析失败，兜底赋值，打警告日志
        start = None
        app_logger.warning(f"[express] 出发日期不可解析，酒店按出发日查询: {req.departure_date!r}")

    offset = 0
    last_out = max(req.travel_days - 1, 1)
    for i, city in enumerate(cities):
        night = nights_by_city[i] if i < len(nights_by_city) else 0
        cin, cout = offset, min(offset + night, last_out)
        offset += night
        # 当天到当天走的城市，不需要查酒店；天气依旧查询
        if cout > cin:
            jobs[f"hotel_{i}"] = _safe(f"酒店{i}", _first(hotel_tools, "searchhotels") or _first(hotel_tools, "find-hotels"), {
                "place": city,
                "checkIn": (start + timedelta(days=cin)).strftime("%Y-%m-%d") if start else req.departure_date,
                "stayNights": cout - cin, "adultCount": req.adult_count, "size": 5,
            })
        # 查询城市天气预报，不传日期返回全部预报，后续再截取有效天数
        jobs[f"weather_{i}"] = _safe(f"天气{i}", _first(weather_tools, "get_weather_forecast"), {
            "city": city,
        })

    # 收集所有任务key，并发一次性执行全部请求
    keys = list(jobs)
    # asyncio.gather等待所有任务完成；_safe内部捕获异常，不会整体崩溃
    results = await asyncio.gather(*jobs.values())
    ctx = dict(zip(keys, results))

    # 日志打印：每个任务返回文本长度，方便排查空数据问题
    app_logger.info(f"[express] 并行收集完成: {[(k, len(v)) for k, v in ctx.items()]}")

    # 把城市列表、路段存入上下文，后面生成行程时复用
    ctx["_cities"] = cities
    ctx["_legs"] = legs
    return ctx


# ============== 步骤 3：规则选定器（纯代码 0s，替代状态机的 LLM 判断） ==============
# 席别优先级顺序，从前到后优先选
_SEAT_ORDER = ("二等座", "硬座", "一等座", "硬卧", "软卧", "无座")
# 能下单的状态，接口原始和压缩简写两种格式都要兼容
_AVAIL_STATUS = ("有票", "有", "候补")

def _dur_to_mins(dur: str) -> int:
    # 把 HH:MM 历时转成总分钟数；解析失败给一个超大值，排序会直接排末尾
    try:
        h, m = str(dur).split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return 10 ** 9

def _seat_available(status: str) -> bool:
    # 判断这个席别能不能选：有票、剩余xx张、候补都算可用
    s = (status or "").strip()
    return s in _AVAIL_STATUS or s.startswith("剩余") or s.endswith("张")

def _pick_train(text: str) -> dict | None:
    # 挑最优火车班次，原始多行和压缩单行两种报文都能解析
    # 只在可购票班次里筛选，打分公式固定，耗时优先再兼顾价格，结果稳定不随机
    # 和老状态机共用一套打分逻辑，保证选车口径一致，不会两边结果不一样

    # 局部导入，防止顶层循环依赖，这个模块别的地方也是这么引
    from app.tools.mcp_tools import parse_ticket_rows
    from app.capabilities.train_multi_segment.train_agent_tool import _compact_to_rows, train_score

    # 优先走原始解析，解析失败再切压缩格式解析
    rows = parse_ticket_rows(text) or _compact_to_rows(text)
    best = None

    for r in rows:
        seats = r.get("seats") or {}
        # 按预设优先级，取当前车次第一个存在的席别
        seat = next((k for k in _SEAT_ORDER if k in seats), None)
        if not seat:
            continue

        status, price = seats[seat]
        # 没票直接跳过这趟车，不参与打分
        if not _seat_available(status):
            continue

        mins = _dur_to_mins(r.get("dur"))
        score = train_score(mins, float(price))
        # 分数更小代表更优，更新最优记录
        if best is None or score < best["score"]:
            best = {
                "no": r["code"],
                "dep": r["dep"],
                "arr": r["arr"],
                "mins": mins,
                "price": float(price),
                "score": score
            }
    return best

def _pick_flight(text: str, price_text: str = "") -> dict | None:
    # 挑选最优航班，解析炸了就返回None，上层自己走降级方案
    # 接口有个坑：航班基础接口经常不带票价，分开两处拿数据
    # 先解析航班时刻信息，再用票价报文按航班号补价格
    # 有价格就挑最便宜；全没价格就挑起飞最早的，价格填0，不直接丢掉航班
    from app.tools.mcp_tools import parse_flight_prices, parse_flight_rows

    # 解析航班基础信息，只保留带航班号的记录
    rows = [
        {"flight_no": r["code"], "price": float(r.get("price") or 0),
         "dep": r.get("dep") or "", "arr": r.get("arr") or ""}
        for r in parse_flight_rows(text) if r.get("code")
    ]
    if not rows:
        return None

    # 有票价报文才去解析价格映射表
    by_flight, _lowest = parse_flight_prices(price_text) if price_text else ({}, 0.0)
    for r in rows:
        # 基础信息里没价格，就从票价映射里捞一下
        if not r["price"]:
            r["price"] = float(by_flight.get(r["flight_no"].upper()) or 0)

    # 优先从有价航班里挑最低价
    priced = [r for r in rows if r["price"] > 0]
    if priced:
        return min(priced, key=lambda r: r["price"])
    # 全都没有价格，退而求其次选起飞时间最早的
    return min(rows, key=lambda r: r.get("dep") or "")


def _pick_hotel(text: str) -> dict | None:
    # 筛选最优酒店，打分逻辑和老状态机保持一致，共用 hotel_rank
    # 先过滤掉离谱低价，评分够高就挑便宜的，评分不够优先选高分，同分再看价格
    # 局部导入，防止循环依赖，前面选车次航班的函数也是这么处理
    from app.capabilities.hotel_multi_segment.hotel_agent_tool import _MIN_HOTEL_PRICE, hotel_rank

    try:
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    hotels = []
    for h in data.get("hotelInformationList") or []:
        # 脏数据过滤，没有酒店名称直接跳过
        if not isinstance(h, dict) or not h.get("name"):
            continue
        price_info = h.get("price")
        message = price_info.get("message", "") if isinstance(price_info, dict) else ""
        # 从返回文本里抠出每晚价格
        price = _number_before(message, "CNY/晚")
        if price:
            hotels.append({
                "name": h["name"],
                "price": price,
                "score": _to_float(h.get("starRating")),
                "address": h.get("address", "")
            })

    # 剔除接口偶尔返回的虚假低价，避免选到异常数据
    valid = [h for h in hotels if h["price"] >= _MIN_HOTEL_PRICE]
    if not valid:
        return None
    # 按统一打分公式选出最优酒店
    return min(valid, key=lambda h: hotel_rank(h["price"], h["score"]))


def _pick_weather(text: str, date: str) -> str:
    # 从高德天气结果里拿指定日期的天气摘要
    # 找不到对应日期就 fallback 第一条预报，解析出错返回空字符串
    try:
        casts = json.loads(text).get("casts", [])
        c = next((x for x in casts if x.get("date") == date), casts[0] if casts else None)
        return f"{c['dayweather']} {c.get('daytemp')}~{c.get('nighttemp')}°C" if c else ""
    except Exception:
        return ""

def _fallback_hotel_brands(hotel_preferences: list[str] | None) -> str:
    # 酒店接口拿不到数据时，输出兜底品牌，用来生成文案
    # 放这里懒加载，避免模块循环依赖
    _COMMON_HOTELS: dict[str, list[str]] = {
        "economy_hotel": ["如家", "汉庭", "7 天", "锦江之星", "格林豪泰", "莫泰"],
        "star_hotel": ["希尔顿", "万豪", "洲际", "香格里拉", "凯悦", "雅高"],
        "hostel": ["花间堂", "途家民宿", "小猪民宿", "美团民宿"],
        "youth_hostel": ["国际青年旅舍（YHA）", "万里路青年旅舍", "如家青旅"],
    }

    # 用户偏好为空或者不在白名单里，默认落到经济酒店
    types = [t for t in (hotel_preferences or []) if t in _COMMON_HOTELS] or ["economy_hotel"]
    # 取前3个品牌拼接
    return "、".join(_COMMON_HOTELS[types[0]][:3])


def _select_choices(req: ExpressRequirement, ctx: dict) -> dict:
    # 核心择优逻辑，一次性把交通、酒店、餐饮全部定好，顺便组装前端展示摘要
    cities = ctx.get("_cities") or _split_cities(req.destination)
    legs = ctx.get("_legs") or _build_legs(req.departure_city, cities)
    # 餐饮偏好自动兜底：美食风格优先特色+本地，否则默认本地小吃
    food = req.food_preferences or (["specialty", "local"] if "food" in req.travel_styles else ["local", "specialty"])

    transports = []      # 筛选成功的交通，给预算计算用
    leg_results = []     # 全路段记录，不管查到没查到都存下来

    for i, (src, dst) in enumerate(legs):
        # 严格按用户给的交通偏好顺序尝试，不再硬编码火车优先
        # 挨个模式试，找到第一个有有效结果就停下；没查到就跳过
        picked = None
        for mode in req.transport_types:
            if mode == "train":
                t = _pick_train(ctx.get(f"train_{i}", ""))
                if t:
                    picked = {"type": "train", **t}
            elif mode == "flight":
                f = _pick_flight(ctx.get(f"flight_{i}", ""), ctx.get(f"flightprice_{i}", ""))
                if f:
                    picked = {"type": "flight", **f}
            if picked:
                break
        if picked:
            picks = dict(picked)
            picks["src"], picks["dst"] = src, dst
            transports.append(picks)
            leg_results.append(("ok", src, dst, picks))
        else:
            leg_results.append(("miss", src, dst, None))

    hotels = []
    hotel_results = []    # 所有城市酒店记录，查到就存，查不到标记兜底

    for i, city in enumerate(cities):
        h = _pick_hotel(ctx.get(f"hotel_{i}", ""))
        if h:
            buildings = dict(h)
            buildings["city"] = city
            hotels.append(buildings)
            hotel_results.append(("ok", city, buildings))
        else:
            hotel_results.append(("fallback", city, None))

    weathers = {}
    for i, city in enumerate(cities):
        w = _pick_weather(ctx.get(f"weather_{i}", ""), req.departure_date)
        if w:
            weathers[city] = w

    # 打包最终选定结果，包含原始明细，方便上层继续处理
    sel = {
        "transports": transports,
        "hotels": hotels,
        "food": food,
        "weathers": weathers,
        "cities": cities,
        "total_legs": len(legs),
        "leg_results": leg_results,
        "hotel_results": hotel_results
    }

    lines = []
    # 拼装交通文本，查不到的也要给用户提示
    for i, (kind, src, dst, pk) in enumerate(leg_results):
        if kind == "ok" and pk["type"] == "train":
            lines.append(f"🚄 交通{i+1}（{src}→{dst}）：{pk['no']} 次 {pk['dep']}出发（历时{pk['mins']//60}小时{pk['mins']%60:02d}分，二等座{pk['price']:.0f}元）")
        elif kind == "ok":
            price_txt = f"{pk['price']:.0f}元" if pk["price"] else "价格待定"
            dep_txt = f"{pk['dep']}出发，" if pk.get("dep") else ""
            lines.append(f"✈️ 交通{i+1}（{src}→{dst}）：{pk.get('flight_no','航班')} {dep_txt}{price_txt}")
        else:
            lines.append(f"🚄 交通{i+1}（{src}→{dst}）：未查询到实时班次（可到站现买或改期，费用按估算计入）")

    # 拼装酒店文本，没拿到真实房价就输出兜底品牌
    for kind, city, h in hotel_results:
        if kind == "ok":
            lines.append(f"🏨 {city}酒店：{h['name']}（{h['price']:.0f}元/晚，评分{h['score']}）")
        else:
            lines.append(f"🏨 {city}住宿：经济连锁（{_fallback_hotel_brands(req.accommodation_types)}等，到店择优选同档位）")

    # 餐饮偏好转成中文展示文案
    lines.append("🍽️ 餐饮偏好：" + "、".join({"specialty": "特色美食", "chain": "连锁快餐", "local": "本地小吃"}[f] for f in food))
    for city, w in weathers.items():
        lines.append(f"🌤️ {city}出发日天气：{w}")

    sel["summary"] = "\n".join(lines) if lines else "未查询到实时数据，正在按常识安排…"
    # 日志只截前一小段，避免打印超长文本
    app_logger.info(f"[express] 规则选定完成: {sel['summary'][:100]}...")
    return sel


# 步骤4：单次LLM生成结构化行程，拼接预算模板
# 快速通道只调用一次大模型输出完整行程，不再多轮交互；生成后交给代码渲染页面

_ITIN_PROMPT = (
    "你是行程规划专家。根据已锁定的信息生成逐日行程，这是全流程唯一的长输出。\n"
    "已锁定信息：\n{info}\n\n"
    "硬规则：\n"
    "1. 全程正好 {days} 天，day 字段从 1 连续编号到 {days}，不重不漏\n"
    "2. 每天四个时段 morning / noon / afternoon / evening 都要有内容，每段 1~2 条，"
    "每条 50~80 字：时间/地点 + 怎么玩或看点 + 价格或耗时 + 交通接驳\n"
    "3. 每天至少 1 条 tips（预约/门票/交通接驳/避坑），每条同样 50~60 字\n"
    "4. 最后一天的 evening 必须包含返程安排\n"
    "5. 餐饮遵循偏好：{food}；多类型每类都体现，特色美食给具体店名\n"
    "6. [多目的地] 若 {cities} 有多个城市，city 字段写当天所在城市，"
    "按已锁定的交通路段在对应日期标明转场；不得漏掉任一城市\n"
    "7. 严禁散文描写、历史科普、客套话\n"
    "8. **只按 schema 提交结构化数据**：正文由系统按你提交的结构渲染，"
    "不要自己写 Markdown 正文、不要写预算表、不要写开场白"
)


def _day_cities(req: ExpressRequirement) -> list[str]:
    # 生成逐日对应的城市列表，和住宿分配、路段日期使用同一套逻辑
    nodes = _plan_cities(req)
    # 空城市或者天数非法，直接返回空数组
    if not nodes or req.travel_days <= 0:
        return []
    out: list[str] = []
    # 按每个城市住宿晚数，重复填充城市到每日列表
    for node, night in zip(nodes, _stay_nights(req.travel_days, len(nodes))):
        out.extend([node] * night)
    return out


from pydantic import ValidationError

async def _generate_itinerary(req: ExpressRequirement, sel: dict, stream) -> list[dict] | None:
    # 快速通道唯一一次LLM长调用，输出结构化逐日行程
    # 输出会经过模型校验；结构不合规返回None，上层逻辑切回旧状态机
    # 游玩城市以计划城市为主，同时合并酒店里的城市，防止酒店查询失败丢城市信息
    plan_cities = _plan_cities(req)
    if not sel["hotels"]:
        cities = _plan_cities(req)
    else:
        # dict.fromkeys用来去重，合并酒店所在城市和原始计划城市
        cities = list(dict.fromkeys([h["city"] for h in sel["hotels"]] + plan_cities))

    # 拼接交通信息：使用全部路段（包含查询失败的路段）
    # 旧版本只拼查询成功的路段，缺失路段会让AI脑补班次，造成路线错乱
    leg_results = sel.get("leg_results")
    if leg_results:
        parts = []
        for kind, src, dst, pk in leg_results:
            if kind == "ok":
                # 火车取车次，航班取航班号
                code = pk["no"] if pk["type"] == "train" else pk.get("flight_no", "")
                parts.append(f"{src}→{dst}{code}")
            else:
                # 该路段实时数据没查到，标记出来让模型按常识规划
                parts.append(f"{src}→{dst}(实时班次未查到，按常识安排该段)")
        transport_line = "；".join(parts)
    elif sel["transports"]:
        # 兜底：使用已经筛选好的交通列表拼接
        transport_line = "；".join(
            f"{tr['src']}→{tr['dst']}{tr['no'] if tr['type']=='train' else tr.get('flight_no','')}"
            for tr in sel["transports"])
    else:
        transport_line = "未查询到实时班次，按常识安排往返交通"

    # 拼接酒店信息：城市、酒店名称、每晚价格
    if sel["hotels"]:
        hotel_line = "；".join(
            f"{h['city']}:{h['name']}({h['price']:.0f}元/晚)" for h in sel["hotels"])
    else:
        hotel_line = "未查询到实时酒店，按经济型预算合理安排（到店再定）"

    # 拼接天气信息
    weather_line = "；".join(f"{c}:{w}" for c, w in sel["weathers"].items()) or "未知"

    # 组装传给大模型的基础信息文本
    info = (
        f"- 目的地：{req.destination}｜出发：{req.departure_date}｜{req.travel_days}天｜"
        f"{req.adult_count}成人{req.children_count}儿童｜预算人均≤{req.budget_max or '不限'}元\n"
        f"- 交通：{transport_line}\n"
        f"- 酒店：{hotel_line}\n"
        f"- 天气：{weather_line}｜风格：{req.travel_styles}"
    )
    city_seq = "、".join(cities) if len(cities) > 1 else "无（单一目的地）"

    # 转换餐饮偏好中文，填充prompt
    food_map = {"specialty": "特色美食", "chain": "连锁快餐", "local": "本地小吃"}
    food_text = "、".join(food_map[f] for f in sel["food"])
    prompt = _ITIN_PROMPT.format(
        info=info, days=req.travel_days, cities=city_seq, food=food_text
    )

    # 初始化通义大模型
    llm = ChatTongyi(
        model=settings.qwen_model_name,
        api_key=settings.dashscope_api_key,
        temperature=settings.qwen_temperature,
    )
    # 向前端推送消息，告知用户正在生成行程
    stream.push(make_event(ROLE_ASSISTANT, "\n📝 正在生成逐日行程…\n"))

    # 导入行程Schema和归一函数
    # 快速通道和老状态机共用同一套ItineraryBody结构，保证两边输出格式统一
    from app.tools.state_transition import ItineraryBody, _normalize_itinerary_days

    # 绑定工具调用，强制模型输出ItineraryBody结构
    bound = llm.bind_tools(
        [ItineraryBody],
        tool_choice={"type": "function", "function": {"name": "ItineraryBody"}},
    )
    try:
        res = await bound.ainvoke(prompt)
        # 取出tool_call里的days数组
        raw_days = list((res.tool_calls[0]["args"] if res.tool_calls else {}).get("days") or [])
    except Exception:
        app_logger.warning("[express] 逐日行程结构化调用失败", exc_info=True)
        return None

    # 模型没返回days数据，直接降级
    if not raw_days:
        app_logger.warning("[express] 模型未返回逐日行程结构（无 tool_calls）")
        return None

    # 调用归一函数：自动修复天数、补最后一天返程文案，校正每日所属城市
    back_text = f"傍晚按已确认的交通班次返程回到{req.departure_city}"
    fixed, fixes = _normalize_itinerary_days(
        raw_days, req.travel_days, back_text=back_text, cities=_day_cities(req))

    # Pydantic二次校验，归一修复后依然不满足规则，就切回状态机
    try:
        body = ItineraryBody.model_validate(
            {"days": fixed}, context={"travel_days": req.travel_days})
    except ValidationError as exc:
        app_logger.warning(f"[express] 逐日行程归一后仍未通过校验：{exc.errors()[:2]}")
        return None

    # 记录本次自动修复了多少处问题
    if fixes:
        app_logger.warning(
            f"[express] 已按 {req.travel_days} 天规范化 {len(fixes)} 处：{'；'.join(fixes[:6])}")

    # 转为字典列表返回给上层
    days_out = [d.model_dump() for d in body.days]
    app_logger.info(f"[express] 逐日行程结构就绪：{len(days_out)} 天（末日含返程）")
    return days_out

def _build_budget(req: ExpressRequirement, sel: dict) -> tuple[str, dict]:
    """纯代码预算计算与明细拼接，口径与 summarize_budget_tool 保持一致，不经过LLM复述。
    返回 (展示文本, 结构化明细)——后者与 state.BudgetBreakdown 同构，供同步进状态机 budget 字段"""
    import math
    people = req.adult_count + req.children_count
    days, nights = req.travel_days, max(req.travel_days - 1, 1)
    rooms = max(math.ceil(people / 2), 1)

    cities = sel.get("cities") or _split_cities(req.destination)
    total_legs = sel.get("total_legs") or len(_build_legs(req.departure_city, cities))

    # 交通费用：真实票价求和，缺失路段按已获取路段均价估算
    leg_prices = [tr["price"] for tr in sel["transports"] if tr["price"] > 0]
    if leg_prices:
        avg_leg = sum(leg_prices) / len(leg_prices)
        transport_price = sum(leg_prices) + avg_leg * max(total_legs - len(leg_prices), 0)
    else:
        transport_price = 500 * max(total_legs, 1)
    transport_cost = transport_price * people

    # 住宿费用：取各城酒店均价，无数据时使用300元/晚估算
    city_prices = [h["price"] for h in sel["hotels"]]
    hotel_price = (sum(city_prices) / len(city_prices)) if city_prices else 300
    accommodation_cost = hotel_price * nights * rooms

    food_cost = 150 * days * people
    attractions_cost = 200 * days * people
    misc_cost = 100 * days * people

    total = transport_cost + accommodation_cost + food_cost + attractions_cost + misc_cost
    per_person = total / people if people else total

    if req.budget_max > 0:
        verdict = "人均未超预算" if per_person <= req.budget_max else "人均超预算（建议下调住宿档位或减天数）"
    else:
        verdict = "未提供预算上限，仅作参考"

    missing_legs = max(total_legs - len(leg_prices), 0)
    if not leg_prices:
        transport_detail = f"（{total_legs} 段按常识估算）"
    elif missing_legs:
        transport_detail = f"（{len(leg_prices)}/{total_legs} 段实时票价，{missing_legs} 段按均价估算）"
    else:
        transport_detail = f"（{total_legs} 段 × 各段票价）"

    hotel_detail = (f"各城均价 {hotel_price:.0f} 元"
                    if city_prices else f"各城估算 {hotel_price:.0f} 元/晚（实时房价不可用）")

    text = (
        f"### 预算明细（{people} 人 / {nights} 晚 / {rooms} 间房 / {len(cities) or 1} 城）\n"
        f"- **交通费用**：{transport_cost:.2f} 元（人均 {transport_price:.0f} 元，{transport_detail}）\n"
        f"- **住宿费用**：{accommodation_cost:.2f} 元（{rooms} 间 × {nights} 晚 × {hotel_detail}）\n"
        f"- **餐饮费用**：{food_cost:.2f} 元（150元/人/天）\n"
        f"- **景点门票**：{attractions_cost:.2f} 元（真实票价优先，缺失按 200元/人/天 估算）\n"
        f"- **其他杂费**：{misc_cost:.2f} 元\n"
        f"**总计：{total:.2f} 元（{people} 人总价）｜人均：{per_person:.2f} 元**\n"
        f"预算结论：{verdict}"
    )
    # ★ 结构化明细（字段与 state.BudgetBreakdown 同构），供 sync_express_state 写入状态机
    breakdown = {
        "transport": transport_cost,
        "accommodation": accommodation_cost,
        "food": food_cost,
        "attractions": attractions_cost,
        "misc": misc_cost,
        "total": total,
    }
    return text, breakdown


async def run_express_planning(req: ExpressRequirement, stream):
    """快速通道主流程：收集 → 选定 → 生成 → 预算拼接，返回完整回复文本。
    调用方（chat_contract_service）拿到返回值后走既有清单生成/压缩/落库链路；
    状态机记忆同步不在此处处理，挪至清单落库后与行程合并执行一次 aupdate_state，
    分两次写入会触发 Ambiguous update 异常。
    无目的地场景：auto_confirm模式下AI自动选定最优目的地（不经过RAG），
    选定失败返回 None，调用方回落状态机。
    """
    if not req.destination:
        picked = await _pick_destination(req)
        if not picked:
            app_logger.warning("[express] 目的地自动选定失败，回落状态机")
            return None
        req.destination, reason = picked.city, picked.reason
        stream.push(make_event(
            ROLE_ASSISTANT, f"🏛️ 已为您选定目的地：{req.destination}（{reason}）\n\n"))

    stream.push(make_event(ROLE_ASSISTANT, "🚀 已识别自动确认需求，启用极速规划模式\n"))

    # 多目的地天数调整：按游玩城市数×2规划紧凑行程，天数不足自动上调并告知用户，单目的地不受影响
    # 使用 _plan_cities 计算，目的地包含出发地时，出发地计入游玩城市
    _cities = _plan_cities(req)
    if len(_cities) > 1:
        _needed = len(_cities) * 2
        if req.travel_days < _needed:
            _old_days = req.travel_days
            req.travel_days = _needed
            stream.push(make_event(ROLE_ASSISTANT,
                f"📅 由于您选择的是 {_old_days} 天，多目的地行程时间比较紧凑，已为您调整到 {_needed} 天\n\n"))

    ctx = await _collect_context(req, stream)
    sel = _select_choices(req, ctx)
    stream.push(make_event(ROLE_ASSISTANT, f"\n{sel['summary']}\n\n"))

    days = await _generate_itinerary(req, sel, stream)
    if not days:
        # 拿不到逐日结构绝不静默出预算（实测：无行程仍推预算，用户只见"正在生成逐日行程…"后跳预算）
        # 回落状态机：调用方已有 None 分支（chat_contract_service），状态机行程步同样强推落库工具
        app_logger.warning("[express] 逐日行程生成失败，放弃快速通道，回落状态机")
        return None
    budget,breakdown = _build_budget(req, sel)

    # 将结构化逐日行程渲染为Markdown正文推送给前端
    from app.services.chat_stream_executor import _push_rendered, _render_itinerary_body
    body = _render_itinerary_body(
        days or [],
        {},
        {
            "adult_count": req.adult_count,
            "children_count": req.children_count,
            "budget_max": req.budget_max,
        },
    )
    if body:
        await _push_rendered(stream, f"\n\n{body}")

    stream.push(make_event(ROLE_ASSISTANT, "\n\n" + budget))
    #   同时返回逐日结构：清单提炼失败时调用方要靠它兜底（此前只返回文本，
    #   DeepSeek 欠费/不返工具调用时直接抛"无可用的结构化行程可兜底"）
    sync = {"sel": sel, "breakdown": breakdown, "itinerary_body": days}
    return f"{sel['summary']}\n\n{body}\n\n{budget}", days, sync

# ============== 步骤 5.5：短期记忆同步 ==============
async def sync_express_state(conversation_id: str, req: ExpressRequirement,
                             reply: str, plan_id: str | None,
                             sync: dict | None = None) -> None:
    """快速通道结束后把上下文一次性写入 LangGraph thread（短期记忆）。
    快速通道绕过状态机，thread 中缺少行程相关状态；同步完成后用户后续调整需求可直接在状态机续接，无需重新提问。
    必须一次性写入全部数据，同一thread多次调用aupdate_state会触发Ambiguous update异常。
    调用时机：清单落库完成后，此时行程数据才完整可用。
    """
    import uuid as _uuid
    from langchain_core.messages import AIMessage, HumanMessage
    from app.agents.handoffs.travel_agent import create_travel_agent
    from app.models.base import async_session_maker
    from app.services.itinerary_plan_service import get_plan

    itinerary_list: list = []
    if plan_id:
        async with async_session_maker() as db:
            plan = await get_plan(db, plan_id, _uuid.UUID(conversation_id))
        itinerary_list = (plan.plan_data.get("itinerary_list") if plan else None) or []

    agent = await create_travel_agent()
    # 提高递归上限，防止长回合被默认25上限截断
    config = {"configurable": {"thread_id": conversation_id}, "recursion_limit": 60}
    requirement = {
        "departure_city": req.departure_city,
        "destination": req.destination,
        "departure_date": req.departure_date,
        "travel_days": req.travel_days,
        "adult_count": req.adult_count,
        "children_count": req.children_count,
        "budget_min": float(req.budget_max or 0),
        "budget_max": float(req.budget_max or 0),
        # 档位口径与 state_transition 的三档同源：express 只有"人均预算上限"一个数，
        #   以其同时充当上下限（min=max），再套同一张阈值表（<3000 经济 / <8000 舒适 / 否则高端）
        "budget_level": ("economy" if (req.budget_max or 0) < 3000
                         else "comfort" if (req.budget_max or 0) < 8000 else "luxury"),
        "travel_styles": req.travel_styles,
        "special_needs": "",
    }
    # 与 _select_choices 同口径：按勾选顺序取首个已知模式（不再默认 train 优先）
    transport = next((m for m in req.transport_types if m in {"train", "flight", "driving"}), "driving")
    updates = {
        "messages": [
            HumanMessage(content=(
                f"[{'自动确认表单' if req.auto_confirm else '多目的地行程'}] "
                f"目的地 {req.destination}，{req.departure_date} 出发，"
                f"{req.travel_days} 天，{req.adult_count + req.children_count} 人，"
                f"人均预算≤{req.budget_max or '不限'}元"
            )),
            AIMessage(content=reply[:2000]),  # 规划结果摘要，避免checkpoint数据膨胀
        ],
        "user_id": "",
        "auto_confirm": True,
        "user_requirement": requirement,
        "selected_destination": req.destination,
        "selected_transport": transport,
        "selected_accommodation_types": req.accommodation_types or ["economy_hotel"],
        "selected_food_types": req.food_preferences or ["local", "specialty"],
        "itinerary": itinerary_list,
        "current_step": "budget_summarization",
    }
    if sync:
        sel = sync.get("sel") or {}
        updates["leg_prices"] = {
            f"{tr['src']}→{tr['dst']}": float(tr["price"])
            for tr in (sel.get("transports") or []) if float(tr.get("price") or 0) > 0
        }
        updates["stay_prices"] = {
            h["city"]: float(h["price"])
            for h in (sel.get("hotels") or []) if float(h.get("price") or 0) > 0
        }
        updates["itinerary_body"] = sync.get("itinerary_body") or []
        if sync.get("breakdown"):
            updates["budget"] = sync["breakdown"]
    # 使用异步aupdate_state，同步update_state会与AsyncPostgresSaver产生调用异常
    await agent.aupdate_state(config, updates)
    app_logger.info("[express] 状态机短期记忆已同步（含 itinerary/预算账本，current_step=budget_summarization）")


