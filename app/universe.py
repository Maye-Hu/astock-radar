"""预设高景气低泡沫行业对比池与入池过滤规则。"""

from __future__ import annotations

from dataclasses import dataclass

from app.db import get_conn, upsert_sector, upsert_stock


@dataclass(frozen=True)
class PresetSector:
    id: str
    name: str
    valuation_template: str
    description: str
    keywords: tuple[str, ...]
    stocks: tuple[tuple[str, str, str], ...]  # (symbol, name, industry_sub)


# 5 个基本面扎实、有长期产业逻辑且尽量避开纯题材炒作的预设赛道（共 40 只）
PRESET_SECTORS: tuple[PresetSector, ...] = (
    PresetSector(
        id="power_grid",
        name="电力设备与储能电网",
        valuation_template="manufacturing_pe_dcf",
        description="特高压电网投资、变压器出海与头部储能逆变器，现金流与订单能见度高",
        keywords=("电网", "特高压", "储能", "逆变器", "变压器", "新能源", "电力", "光伏", "锂电", "电池"),
        stocks=(
            ("600406", "国电南瑞", "电网自动化"),
            ("002028", "思源电气", "输变电设备"),
            ("601877", "正泰电器", "低压电器/光伏"),
            ("300274", "阳光电源", "逆变器/储能"),
            ("600089", "特变电工", "变压器/多晶硅"),
            ("002270", "华明装备", "变压器分接开关"),
            ("300750", "宁德时代", "动力与储能电池"),
            ("688390", "固德威", "组串逆变器"),
        ),
    ),
    PresetSector(
        id="medtech_pharma",
        name="医药器械与创新药",
        valuation_template="growth_peg_ps",
        description="医疗设备国产替代、高壁垒创新药及海外授权管线，兼具刚需与研发壁垒",
        keywords=("创新药", "医疗器械", "医药", "集采", "临床", "医保", "CXO", "生物科技"),
        stocks=(
            ("300760", "迈瑞医疗", "医疗器械龙头"),
            ("600276", "恒瑞医药", "创新药"),
            ("603259", "药明康德", "CXO平台"),
            ("688271", "联影医疗", "高端影像设备"),
            ("300015", "爱尔眼科", "医疗服务"),
            ("600436", "片仔癀", "品牌中药"),
            ("000963", "华东医药", "医药制造/医美"),
            ("002007", "华兰生物", "血制品/疫苗"),
        ),
    ),
    PresetSector(
        id="semi_compute",
        name="半导体设备与算力硬件",
        valuation_template="growth_peg_ps",
        description="晶圆厂扩产刚需设备、光模块与高速PCB算力基础设施，关注真实订单与国产替代",
        keywords=("半导体", "芯片", "晶圆", "光模块", "服务器", "算力", "AI", "PCB", "国产替代"),
        stocks=(
            ("002371", "北方华创", "半导体设备"),
            ("688012", "中微公司", "刻蚀设备"),
            ("300308", "中际旭创", "高速光模块"),
            ("002463", "沪电股份", "算力PCB"),
            ("601138", "工业富联", "AI服务器制造"),
            ("688981", "中芯国际", "晶圆代工"),
            ("688072", "拓荆科技", "薄膜沉积设备"),
            ("002049", "紫光国微", "特种集成电路"),
        ),
    ),
    PresetSector(
        id="auto_parts",
        name="汽车与核心零部件",
        valuation_template="manufacturing_pe_dcf",
        description="电动化与智能驾驶渗透下的整车龙头及高市占率热管理/底盘/车灯零部件",
        keywords=("新能源汽车", "汽车", "零部件", "智能驾驶", "智驾", "出海", "乘用车", "热管理"),
        stocks=(
            ("002594", "比亚迪", "新能源整车"),
            ("600660", "福耀玻璃", "汽车玻璃"),
            ("002050", "三花智控", "热管理核心件"),
            ("601689", "拓普集团", "轻量化底盘"),
            ("603596", "伯特利", "线控制动"),
            ("601799", "星宇股份", "车灯"),
            ("002920", "德赛西威", "智能座舱/智驾"),
            ("600741", "华域汽车", "综合零部件"),
        ),
    ),
    PresetSector(
        id="high_div_energy",
        name="高股息能源与公用事业",
        valuation_template="cyclical_pb_roe",
        description="水核电力与现金流充沛的传统能源龙头，看重 PB-ROE 与稳定分红安全垫",
        keywords=("火电", "水电", "核电", "煤炭", "油气", "石油", "分红", "股息", "电价", "电力"),
        stocks=(
            ("600900", "长江电力", "水电龙头"),
            ("601088", "中国神华", "煤电一体化"),
            ("600938", "中国海油", "海上油气"),
            ("601985", "中国核电", "核电运营"),
            ("600011", "华能国际", "火电/新能源"),
            ("600886", "国投电力", "水火风光"),
            ("601857", "中国石油", "油气全产业链"),
            ("600025", "华能水电", "流域水电"),
        ),
    ),
)


def seed_presets_if_empty() -> bool:
    """仅当 sectors 表为空时初始化预设赛道与股票池。"""
    with get_conn() as conn:
        count = conn.execute("SELECT COUNT(*) FROM sectors").fetchone()[0]
        if count > 0:
            return False

    for sec in PRESET_SECTORS:
        upsert_sector(
            sector_id=sec.id,
            name=sec.name,
            valuation_template=sec.valuation_template,
            keywords=list(sec.keywords),
            description=sec.description,
            is_preset=True,
        )
        for symbol, name, sub in sec.stocks:
            upsert_stock(symbol=symbol, name=name, sector_id=sec.id, industry_sub=sub)
    return True
