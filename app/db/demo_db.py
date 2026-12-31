"""SQLite 结构化导医与动态 7 天演示库（WAL 模式，7 张核心表）。

设计约束：
1. 严格区分公开导医表（floor_directory / navigation_routes / departments）与演示业务表
   （appointment_slots / demo_patients / demo_appointments / demo_lab_reports）；
2. 每次服务启动自动执行 ensure_rolling_demo_slots()，按系统当前日期清理过期号源并补齐
   T+0 至 T+6 演示号源，确保答辩当天查询“明天”永不过期，且同日结果稳定不跳变；
3. 严禁存储任何真实患者姓名、身份证号或手机号，演示档案全部为内置虚构数据。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Iterator


DEMO_DATA_NOTICE = (
    "以下号源、挂号费用、就诊卡及检验报告信息均为系统内置演示数据，非医院实时生产数据，"
    "实际请以武汉协和医院官方微信公众号（whuh.com）或现场公告为准。"
)

WHUH_PUBLIC_MAP_URL = "https://www.whuh.com"

# 1. 主院区已公开重点楼层对照表（仅收录官网公开信息，不编造未公开诊室号）
SEED_FLOOR_DIRECTORY: list[tuple[str, str, str, str]] = [
    (
        "门诊大楼",
        "1F（一楼大厅）",
        "综合收费处、导医咨询台（027-85726754）、门诊事务办理处（当日退号）、综合西药房（部分窗口）、便民轮椅借用点",
        "一楼正门设无障碍坡道，大厅内设医用客梯与无障碍直梯",
    ),
    (
        "门诊大楼",
        "2F–6F（二楼至六楼）",
        "各临床专科普通/专家门诊候诊区；每层均配置自助挂号缴费机与报告打印机，减少往返一楼排队",
        "乘门诊大楼医用直梯可达各层；推轮椅请认准无障碍直梯，勿乘扶梯",
    ),
    (
        "门诊大楼",
        "5F（五楼）",
        "中药房（草药房/饮片房）、口腔医疗中心",
        "乘门诊大楼客梯或无障碍直梯至 5 楼，按楼层指示分区前往",
    ),
    (
        "门诊大楼",
        "6F B区（六楼 B 区）",
        "康复医学科门诊（骨科术后康复、神经康复与肌骨理疗）",
        "乘无障碍医用直梯至 6 楼，出梯按标识前往 B 区候诊报到",
    ),
    (
        "门诊大楼",
        "7F（七楼）",
        "综合西药房（部分发药窗口，按缴费回执标注楼层领取）",
        "乘门诊大楼客梯直达 7 楼，核对电子叫号屏窗口号取药",
    ),
    (
        "门诊大楼",
        "8F（八楼）",
        "门诊办公室（027-85726911，受理意见建议与门诊事务协调）",
        "乘门诊大楼客梯至 8 楼，工作时间受理业务",
    ),
    (
        "门诊大楼",
        "9F（九楼）",
        "国际 VIP 门诊、部分名医门诊与特需门诊",
        "乘门诊大楼直达电梯至 9 楼，凭预约回执报到",
    ),
    (
        "2 号综合楼（老门诊楼）",
        "3F（三楼）",
        "名医门诊（部分特需与高年资专家出诊区）",
        "从主院区内部通道按标识前往 2 号综合楼，乘电梯至 3 楼",
    ),
    (
        "外科病房大楼（外科 1 号楼）",
        "1F（一楼大厅）",
        "一站式入出院中心（住院预约登记、入院手续与床位衔接）",
        "一楼入口设无障碍通道，办理入院请携纸质入院证与证件",
    ),
    (
        "外科病房大楼",
        "M 层（夹层）",
        "输血科",
        "乘外科楼标注有 M 层（夹层）按钮的电梯或经对应楼梯到达",
    ),
    (
        "放射与大型医技检查区",
        "以检查申请单右上方地址为准",
        "放射科常规 DR 拍片、螺旋 CT（平扫/增强）、核磁共振（MRI）等大型医技检查",
        "不同设备所在分区存在差异，务必先核对申请单右上方地址，可向门诊一楼导医台确认直梯路线",
    ),
]

# 2. 主院区高频院内导航路线卡片（每条含常规路线 + 老人/轮椅无障碍路线）
SEED_NAVIGATION_ROUTES: list[dict[str, object]] = [
    {
        "destination": "放射科",
        "aliases": "放射科,拍片,X光,DR,CT,增强CT,核磁,核磁共振,MRI,MR,影像检查,医技检查",
        "building_name": "院内放射与大型医技检查区（以检查申请单右上方标注为准）",
        "floor_label": "按设备分区分布（DR / CT / MRI 分区登记）",
        "elevator_info": "先在门诊大楼一楼大厅核对检查单标注的楼宇与分区，前往对应医技楼层时优先乘坐医用直梯（带老人/轮椅走无障碍直梯）",
        "standard_steps": [
            "步骤 1：完成医生开单与线上/本层自助机缴费，保存好纸质或电子检查申请单。",
            "步骤 2：重点核对【检查申请单右上方】印制的具体楼宇名称、楼层与登记窗口号（DR 拍片、CT、MRI 所在机房分区可能不同）。",
            "步骤 3：从门诊大楼出发按院内蓝白导视牌或向门诊一楼导医台（027-85726754）确认对应楼栋与电梯号，前往指定放射科预约登记处扫码排号。",
            "步骤 4：候检时按要求移除扫描部位金属物品；增强 CT 或 MRI 请提前向技师核对造影剂、二甲双胍或体内金属植入物禁忌。",
        ],
        "accessible_steps": [
            "步骤 1：陪同老人优先从【解放大道正门（主入口）】经无障碍坡道进入门诊大楼一楼大厅，步行距离最短。",
            "步骤 2：在门诊一楼导医台/便民服务中心凭有效证件借用便民轮椅或使用共享轮椅，同时请导医协助核对检查单右上方的具体放射机房位置。",
            "步骤 3：推轮椅前往目标楼层时，全程候乘标有“无障碍/医用直梯”的电梯，切勿乘坐自动扶梯。",
            "步骤 4：抵达放射科登记处后说明患者高龄/行动不便，按窗口指引在无障碍候检区等待并完成检查。",
        ],
        "accessibility_tips": "门诊一楼导医台提供轮椅借用指引与人工帮扶；行动不便老人行 CT/MRI 检查建议家属全程陪同协助上下检查床。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "因常规 DR、增强 CT、磁共振（MRI）机房分布存在差异，缴费后请务必以【检查申请单右上方具体地址】及当日门诊大厅电子导诊屏为准。",
    },
    {
        "destination": "门诊大厅",
        "aliases": "门诊大厅,主入口,大门,哪个门,入口,进门,导医台,挂号大厅,门诊大楼,解放大道,新华路",
        "building_name": "门诊大楼（主院区：江汉区解放大道 1277 号）",
        "floor_label": "1F（一楼大厅）",
        "elevator_info": "一楼大厅连通门诊大楼医用客梯与无障碍直梯，可直达 2–9 层各临床诊区及药房",
        "standard_steps": [
            "步骤 1：公共交通首选武汉地铁 2 号线或 6 号线至“中山公园站”下车，步行数分钟从【解放大道正门（主入口）】进入直达门诊大楼一楼正门。",
            "步骤 2：若从新华路方向前来或早高峰需避开解放大道车流，可参考【新华路侧门】分流进出，但步行至门诊大厅距离略远于解放大道正门。",
            "步骤 3：进入门诊一楼大厅后，可在综合导医台（027-85726754）问询楼层，或直接乘电梯至目标科室所在楼层使用本层自助机挂号、缴费与报到。",
        ],
        "accessible_steps": [
            "步骤 1：【带老人/轮椅首选解放大道正门（主入口）】紧邻门诊大楼正门且路面平缓设无障碍坡道，最省脚程；若自驾/打车（含从新华路方向来），建议先在合规临时落客点由家属护送老人进入门诊大厅，司机再前往周边停车场泊车。",
            "步骤 2：进门诊一楼大厅后，直接前往【一楼导医咨询台 / 便民服务中心】借用便民轮椅或扫码使用共享轮椅。",
            "步骤 3：推行轮椅请认准门诊大楼【无障碍医用直梯】上下楼，避开扶梯；缴费与打票尽量在就诊所在楼层的自助机（2–6 层均有）完成，减少往返奔波。",
        ],
        "accessibility_tips": "带老人复查首选解放大道正门入门诊一楼大厅；一楼导医台提供轮椅借用与老年人工协助，2–6 层均设自助机。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "当日各出入口临时交通管制请以现场安保及院内标识为准；如挂号单为骨科医院请前往江汉区马场路 109 号，勿跑错至主院区。",
    },
    {
        "destination": "西药房",
        "aliases": "西药房,综合药房,取药,拿西药,中成药,药房",
        "building_name": "门诊大楼",
        "floor_label": "1F（一楼）与 7F（七楼）",
        "elevator_info": "一楼西药房步行直达；七楼西药房乘门诊大楼医用客梯/无障碍直梯至 7 楼",
        "standard_steps": [
            "步骤 1：医生开方后，通过官方微信或当前楼层自助机完成处方缴费。",
            "步骤 2：查看微信缴费回执或纸质缴费单上标注的【取药楼层（一楼或七楼）与窗口号】。",
            "步骤 3：前往对应楼层西药房，待电子叫号屏显示姓名后持就诊卡或电子条码领药，并当面核对姓名、药名与用法标签。",
        ],
        "accessible_steps": [
            "步骤 1：先在就诊本层自助机或手机端完成处方缴费，减少带老人来回排队。",
            "步骤 2：核对回执取药楼层——如在 1 楼可直接乘无障碍直梯下至大厅；如在 7 楼则乘无障碍直梯直达 7 楼西药房。",
            "步骤 3：可由家属凭就诊凭证前往窗口排队领药，让老人在候药区座椅休息。",
        ],
        "accessibility_tips": "西药与中成药在门诊一楼或七楼综合西药房领取，中草药饮片则在门诊五楼中药房领取。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "药品一经发出原则上不予退换；具体窗口以当次缴费电子回执或单据标注为准。",
    },
    {
        "destination": "中药房",
        "aliases": "中药房,草药房,中药饮片,抓中药,代煎中药",
        "building_name": "门诊大楼",
        "floor_label": "5F（五楼）",
        "elevator_info": "乘门诊大楼医用客梯或无障碍直梯至 5 楼，按导视前往中药房区域",
        "standard_steps": [
            "步骤 1：完成中医科中药饮片处方缴费，确认缴费回执。",
            "步骤 2：乘坐门诊大楼电梯至【五楼】，按楼层指引牌前往中药房（草药房）窗口。",
            "步骤 3：按叫号屏提示取药或按现场说明办理中药代煎登记。",
        ],
        "accessible_steps": [
            "步骤 1：从门诊一楼大厅或就诊楼层乘坐【无障碍医用直梯】至 5 楼。",
            "步骤 2：出电梯后按无障碍通道标识前往五楼中药房，可由家属代为排队登记取药或办理代煎。",
        ],
        "accessibility_tips": "门诊五楼同时设有中药房与口腔医疗中心，到层后注意区分区域指示牌。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "西药与中成药请前往门诊一楼或七楼西药房，中药饮片请至门诊五楼中药房。",
    },
    {
        "destination": "口腔医疗中心",
        "aliases": "口腔医疗中心,口腔科,看牙,拔牙,牙科",
        "building_name": "门诊大楼",
        "floor_label": "5F（五楼）",
        "elevator_info": "乘门诊大楼医用客梯或无障碍直梯至 5 楼",
        "standard_steps": [
            "步骤 1：从解放大道正门进入门诊大楼一楼大厅。",
            "步骤 2：乘门诊大楼客梯至【五楼】，按标识前往口腔医疗中心分诊台刷卡/扫码报到候诊。",
        ],
        "accessible_steps": [
            "步骤 1：从解放大道正门无障碍坡道进一楼大厅，必要时向一楼导医台借用轮椅。",
            "步骤 2：乘坐【无障碍医用直梯】直达五楼口腔医疗中心分诊台报到。",
        ],
        "accessibility_tips": "口腔治疗耗时较长，建议提前在线预约分时段号源；拔牙前如服抗凝药请主动告知医师。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "",
    },
    {
        "destination": "康复医学科",
        "aliases": "康复医学科,康复科,理疗,康复门诊",
        "building_name": "门诊大楼",
        "floor_label": "6F B区（六楼 B 区）",
        "elevator_info": "乘门诊大楼无障碍医用直梯至 6 楼，出梯按标识前往 B 区",
        "standard_steps": [
            "步骤 1：从解放大道正门进入门诊大楼一楼大厅。",
            "步骤 2：乘门诊大楼电梯至【六楼】，按导视牌前往【B 区】康复医学科分诊台报到。",
        ],
        "accessible_steps": [
            "步骤 1：优先从解放大道正门平缓入口进门诊一楼大厅，向导医台借用轮椅。",
            "步骤 2：候乘【无障碍医用直梯】直达六楼，沿无障碍通道前往六楼 B 区康复医学科报到。",
        ],
        "accessibility_tips": "康复患者及术后老人行动不便，建议家属陪同并全程使用无障碍直梯。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "",
    },
    {
        "destination": "名医与特需门诊",
        "aliases": "名医门诊,特需门诊,国际VIP门诊,VIP门诊,老门诊楼,2号综合楼",
        "building_name": "2 号综合楼（老门诊楼）3F / 门诊大楼 9F",
        "floor_label": "2 号综合楼三楼（名医门诊）或 门诊九楼（国际 VIP / 名医门诊）",
        "elevator_info": "门诊九楼乘门诊大楼直达电梯至 9 楼；2 号综合楼三楼按院内标识前往老门诊楼乘梯至 3 楼",
        "standard_steps": [
            "步骤 1：先核对微信预约回执上标注的出诊楼宇是【2 号综合楼三楼】还是【门诊大楼九楼】。",
            "步骤 2：前往对应楼宇乘电梯到达目标楼层，凭实名预约信息在诊区前台报到候诊。",
        ],
        "accessible_steps": [
            "步骤 1：进主院区后先在一楼导医台核对预约单对应的具体楼栋（门诊九楼或 2 号综合楼三楼）并借用轮椅。",
            "步骤 2：全程使用无障碍直梯抵达对应楼层报到。",
        ],
        "accessibility_tips": "名医与特需门诊分布在两处楼宇，进院前先核对挂号回执楼栋名称。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "名医门诊与国际 VIP 门诊挂号费标准与普通门诊不同，以官方预约界面公示为准。",
    },
    {
        "destination": "一站式入出院中心",
        "aliases": "一站式入出院中心,办理住院,住院处,入出院中心,外科一号楼,外科楼",
        "building_name": "外科病房大楼（外科 1 号楼）",
        "floor_label": "1F（一楼大厅）",
        "elevator_info": "位于外科一号楼一楼大厅，无需换乘高层电梯；办理完毕后乘外科楼病区专用梯上病房",
        "standard_steps": [
            "步骤 1：携医师开具的纸质入院证、有效身份证件与医保凭证，按院内导视牌前往【外科一号楼一楼大厅】。",
            "步骤 2：在“一站式入出院中心”办理住院预约登记、医保登记及入院手续，并核对目标病区楼层。",
        ],
        "accessible_steps": [
            "步骤 1：如患者行动不便，可从解放大道主入口或由家属协助借用轮椅后，沿院内无障碍通道前往外科一号楼一楼大厅。",
            "步骤 2：办理入院手续后，由家属推轮椅乘外科楼医用直梯前往指定住院病区。",
        ],
        "accessibility_tips": "也可先通过“武汉协和医院”官方微信进入“住院服务-住院预约”线上登记，减少现场等候。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "",
    },
    {
        "destination": "输血科",
        "aliases": "输血科,M层,夹层",
        "building_name": "外科病房大楼（外科楼）",
        "floor_label": "M 层（夹层，位于一楼与二楼之间）",
        "elevator_info": "乘外科楼标注有 M 层按钮的电梯到达",
        "standard_steps": [
            "步骤 1：按主院区指示牌前往外科病房大楼。",
            "步骤 2：乘坐标注有【M 层】的电梯或沿对应指示楼梯前往外科楼 M 层（夹层）输血科。",
        ],
        "accessible_steps": [
            "步骤 1：推轮椅进入外科楼一楼大厅，候乘停靠【M 层】的无障碍医用电梯直达输血科。",
        ],
        "accessibility_tips": "M 层为夹层，请留意电梯轿厢按钮是否有 M 层停靠标识。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "",
    },
    {
        "destination": "门诊办公室",
        "aliases": "门诊办公室,投诉,意见反馈,门诊事务",
        "building_name": "门诊大楼",
        "floor_label": "8F（八楼）",
        "elevator_info": "乘门诊大楼客梯或无障碍直梯至 8 楼",
        "standard_steps": [
            "步骤 1：进入门诊大楼一楼大厅，乘电梯至【八楼】门诊办公室（工作时间电话：027-85726911）。",
            "步骤 2：若办理当日退号或常规盖章，请前往【门诊一楼门诊事务办理处】。",
        ],
        "accessible_steps": [
            "步骤 1：乘门诊大楼无障碍医用直梯直达八楼门诊办公室，或直接致电 027-85726911 咨询减少奔波。",
        ],
        "accessibility_tips": "当日退号请去一楼门诊事务办理处，意见建议与行政协调去八楼门诊办公室。",
        "public_map_url": WHUH_PUBLIC_MAP_URL,
        "special_notice": "",
    },
]

# 3. 主院区重点科室字典（严格单院区口径，含骨科多院区防走错提示）
SEED_DEPARTMENTS: list[dict[str, str]] = [
    {
        "dept_name": "心血管内科",
        "aliases": "心内科,心血管内科,心血管,心脏内科,冠心病,高血压,支架复查,心律失常,心衰,房颤",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼（具体诊区楼层以当日挂号回执及门诊大厅电子导诊屏为准）",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30（部分周末下午至 17:00）",
        "scope_summary": "国家级重点学科与国家临床重点专科；主治冠心病与支架术后复查、高血压规范管理、心律失常/起搏器随访、心力衰竭及血脂异常评估。",
        "fee_policy_note": "支持武汉市/省本级医保及异地就医备案直接结算；在线支持提前 14 天每日 7:30 放号（号源与挂号费以官方公众号为准）。",
        "campus_warning": "",
    },
    {
        "dept_name": "心脏大血管外科",
        "aliases": "心外科,心脏大血管外科,心脏外科,瓣膜手术,搭桥复查,主动脉夹层",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼；住院病区与手术室位于外科病房大楼",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "国家临床重点专科；主治心脏瓣膜病外科评估与术后随访、主动脉夹层/动脉瘤大血管外科、先天性心脏病及冠脉搭桥术后复查。",
        "fee_policy_note": "支持医保实时结算；复查请携带既往出院小结、心脏彩超及抗凝指标单。",
        "campus_warning": "",
    },
    {
        "dept_name": "老年病科",
        "aliases": "老年病科,老年科,综合医疗科,老人复查,老年综合复查,多病共存",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼（建议由解放大道正门入一楼导医台借轮椅并乘无障碍直梯）",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "湖北省老年医学核心专科；适合同时合并高血压、冠心病、糖尿病、脑血管病等多种慢性病的高龄老人进行一站式统筹复查与多重用药评估。",
        "fee_policy_note": "支持门诊共济与慢特病绑定结算；若老人复查目标明确指向单一专科（如心内科、内分泌科），可直接挂对应专科。",
        "campus_warning": "",
    },
    {
        "dept_name": "消化内科",
        "aliases": "消化内科,消化科,胃镜,肠镜,胃炎,胃溃疡,幽门螺杆菌,肝胆内科",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼（内镜预约以缴费后检查申请单右上方地址为准）",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "国家临床重点专科；涵盖慢性胃炎、消化性溃疡、幽门螺杆菌、胃食管反流、肝胆胰疾病及胃肠镜微创诊疗随访。",
        "fee_policy_note": "支持医保结算；普通/无痛胃肠镜需先面诊评估开单后再行预约。",
        "campus_warning": "",
    },
    {
        "dept_name": "血液科",
        "aliases": "血液科,血液内科,血液病研究所,贫血,血小板,白血病,淋巴瘤,骨髓移植",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "国家重点学科及临床重点专科；主治各类贫血、血细胞异常、白血病/淋巴瘤/骨髓瘤规范随访、出凝血疾病与移植后复查。",
        "fee_policy_note": "支持门诊慢特病及异地医保备案直接结算；复查建议携带既往血常规与骨穿病理报告。",
        "campus_warning": "",
    },
    {
        "dept_name": "神经内科",
        "aliases": "神经内科,神内,脑梗复查,卒中复查,帕金森,头晕,偏头痛,癫痫,失眠",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "国家重点学科及临床重点专科；主治脑血管病二级预防复查、帕金森病、癫痫、头痛眩晕、睡眠障碍及神经免疫疾病。",
        "fee_policy_note": "支持医保结算；突发口角歪斜/言语不清/半身无力属急性卒中急症，请直奔急诊或拨打 120。",
        "campus_warning": "",
    },
    {
        "dept_name": "呼吸与危重症医学科",
        "aliases": "呼吸内科,呼吸科,呼吸与危重症医学科,慢阻肺,哮喘,肺结节,慢性咳嗽,肺炎",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "国家重点学科及临床重点专科；主治哮喘、慢阻肺（COPD）、肺结节影像随访、肺部感染及睡眠呼吸暂停评估。",
        "fee_policy_note": "支持医保结算；复查肺结节请携带历次胸部薄层 CT 胶片或电子影像便于前后对比。",
        "campus_warning": "",
    },
    {
        "dept_name": "内分泌科",
        "aliases": "内分泌科,内分泌,糖尿病,血糖,甲状腺,甲亢,甲减,甲状腺结节,痛风,骨质疏松",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "专注糖尿病慢病与并发症筛查、甲状腺疾病、骨质疏松、痛风高尿酸及代谢综合征评估。",
        "fee_policy_note": "支持门诊慢特病绑定与医保结算；查空腹血糖清晨暂缓用降糖药并随身备早餐与糖果。",
        "campus_warning": "",
    },
    {
        "dept_name": "骨科",
        "aliases": "骨科,脊柱外科,关节外科,创伤骨科,骨科医院,腰椎间盘突出,骨折,膝关节",
        "campus": "骨科医院（江汉区马场路 109 号）/ 主院区部分排班",
        "location": "大量骨科门诊与住院病区位于独立院区【协和骨科医院：江汉区马场路 109 号】；主院区排班以挂号单为准",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30（具体院区排班以官方公众号为准）",
        "scope_summary": "首批国家临床重点专科；涵盖脊柱外科、关节外科、创伤骨科、骨肿瘤与数字骨科诊疗。",
        "fee_policy_note": "支持医保实时结算；复查请带齐 X 光、CT、MRI 胶片或电子影像。",
        "campus_warning": "⚠️ 跨院区防走错提醒：武汉协和骨科医院设有独立院区（湖北省武汉市江汉区马场路 109 号，临近地铁 3/6 号线），出发前请务必核对电子挂号单上的院区名称，避免误跑到解放大道 1277 号主院区！",
    },
    {
        "dept_name": "康复医学科",
        "aliases": "康复医学科,康复科,术后康复,脑梗康复,理疗,颈椎病",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼 6 楼 B 区",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "提供骨科术后康复、脑卒中偏瘫/言语吞咽神经康复、颈肩腰腿痛及运动损伤物理治疗评估。",
        "fee_policy_note": "支持医保按政策结算；推轮椅可乘门诊大楼无障碍直梯直达 6 楼 B 区。",
        "campus_warning": "",
    },
    {
        "dept_name": "口腔医疗中心",
        "aliases": "口腔医疗中心,口腔科,牙科,拔牙,智齿,正畸,种牙",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼 5 楼",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "覆盖龋齿/根管治疗、牙周病、复杂牙及阻生智齿拔除、修复种植、正畸与儿童口腔。",
        "fee_policy_note": "部分基础治疗支持医保结算，修复/正畸/种植以现场及医保目录口径为准。",
        "campus_warning": "",
    },
    {
        "dept_name": "全科医学科",
        "aliases": "全科医学科,全科,综合评估,体检异常,不知道挂什么科",
        "campus": "主院区（解放大道 1277 号）",
        "location": "主院区门诊大楼",
        "clinic_hours": "周一至周日 上午 8:00–12:00，下午 14:30–17:30",
        "scope_summary": "面向症状不够明确、涉及多系统、体检发现多项异常指标或需初步分诊与连续管理的患者。",
        "fee_policy_note": "支持普通门诊医保统筹结算。",
        "campus_warning": "",
    },
]

# 4. 虚构演示号源医师模板（显式标注演示，绝不使用真实在职医师排班冒充实时数据）
DEMO_DOCTOR_TEMPLATES: list[tuple[str, str, float]] = [
    ("普通号（演示）", "值班主治医师（演示）", 15.0),
    ("副主任医师（演示）", "示例副高专家（演示）", 30.0),
    ("主任医师（演示）", "示例正高专家（演示）", 50.0),
]

# 5. 内置虚构演示患者档案（零真实 PII）
SEED_DEMO_PATIENTS: list[tuple[str, str, str, float, str]] = [
    ("WHUH-DEMO-1001", "张明", "6688", 368.50, "正常（演示卡）"),
    ("WHUH-DEMO-1002", "李芳", "6688", 152.00, "正常（演示卡）"),
]


class DemoDatabase:
    """封装 SQLite WAL 连接、7 表初始化与动态 7 天滚动演示号源生成。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialized = False

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self, today: date | None = None) -> None:
        """幂等建表、写入公开导医与演示档案种子，并滚动刷新 T+0..T+6 演示号源。"""
        with self.connect() as conn:
            self._create_tables(conn)
            self._seed_public_tables(conn)
            self._seed_demo_patients_and_records(conn, today=today)
            self._ensure_rolling_demo_slots(conn, today=today)
        self._initialized = True

    def is_ready(self) -> bool:
        try:
            with self.connect() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM sqlite_master WHERE type='table' AND name='appointment_slots'"
                ).fetchone()
                return bool(row and row["cnt"] == 1)
        except sqlite3.Error:
            return False

    def ensure_rolling_demo_slots(self, today: date | None = None) -> int:
        """对外暴露滚动刷新入口，支持启动刷新与跨日单元测试验证。"""
        with self.connect() as conn:
            return self._ensure_rolling_demo_slots(conn, today=today)

    @staticmethod
    def _create_tables(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS floor_directory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                building_name TEXT NOT NULL,
                floor_label TEXT NOT NULL,
                areas TEXT NOT NULL,
                elevator_notes TEXT NOT NULL,
                UNIQUE(building_name, floor_label)
            );

            CREATE TABLE IF NOT EXISTS navigation_routes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                destination TEXT UNIQUE NOT NULL,
                aliases TEXT NOT NULL,
                building_name TEXT NOT NULL,
                floor_label TEXT NOT NULL,
                elevator_info TEXT NOT NULL,
                standard_steps_json TEXT NOT NULL,
                accessible_steps_json TEXT NOT NULL,
                accessibility_tips TEXT NOT NULL,
                public_map_url TEXT NOT NULL,
                special_notice TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS departments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dept_name TEXT UNIQUE NOT NULL,
                aliases TEXT NOT NULL,
                campus TEXT NOT NULL DEFAULT '主院区（解放大道1277号）',
                location TEXT NOT NULL,
                clinic_hours TEXT NOT NULL,
                scope_summary TEXT NOT NULL,
                fee_policy_note TEXT NOT NULL,
                campus_warning TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS appointment_slots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dept_name TEXT NOT NULL,
                slot_date TEXT NOT NULL,
                time_period TEXT NOT NULL,
                doctor_title TEXT NOT NULL,
                doctor_name TEXT NOT NULL,
                remaining_count INTEGER NOT NULL,
                demo_fee_yuan REAL NOT NULL,
                UNIQUE(dept_name, slot_date, time_period, doctor_title)
            );

            CREATE TABLE IF NOT EXISTS demo_patients (
                demo_card_no TEXT PRIMARY KEY,
                patient_name TEXT NOT NULL,
                verify_code TEXT NOT NULL,
                demo_balance_yuan REAL NOT NULL,
                card_status TEXT NOT NULL DEFAULT '正常（演示卡）'
            );

            CREATE TABLE IF NOT EXISTS demo_appointments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                demo_card_no TEXT NOT NULL REFERENCES demo_patients(demo_card_no),
                dept_name TEXT NOT NULL,
                visit_date TEXT NOT NULL,
                status TEXT NOT NULL,
                demo_fee_yuan REAL NOT NULL,
                UNIQUE(demo_card_no, dept_name, visit_date)
            );

            CREATE TABLE IF NOT EXISTS demo_lab_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                demo_card_no TEXT NOT NULL REFERENCES demo_patients(demo_card_no),
                report_title TEXT NOT NULL,
                report_date TEXT NOT NULL,
                items_json TEXT NOT NULL,
                followup_dept_guide TEXT NOT NULL,
                UNIQUE(demo_card_no, report_title)
            );

            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                history_json TEXT NOT NULL DEFAULT '[]',
                slots_json TEXT NOT NULL DEFAULT '{}',
                authorized_patient_id TEXT DEFAULT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )

    @staticmethod
    def _seed_public_tables(conn: sqlite3.Connection) -> None:
        conn.executemany(
            """
            INSERT OR REPLACE INTO floor_directory (building_name, floor_label, areas, elevator_notes)
            VALUES (?, ?, ?, ?)
            """,
            SEED_FLOOR_DIRECTORY,
        )

        for route in SEED_NAVIGATION_ROUTES:
            conn.execute(
                """
                INSERT OR REPLACE INTO navigation_routes (
                    destination, aliases, building_name, floor_label, elevator_info,
                    standard_steps_json, accessible_steps_json, accessibility_tips,
                    public_map_url, special_notice
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    route["destination"],
                    route["aliases"],
                    route["building_name"],
                    route["floor_label"],
                    route["elevator_info"],
                    json.dumps(route["standard_steps"], ensure_ascii=False),
                    json.dumps(route["accessible_steps"], ensure_ascii=False),
                    route["accessibility_tips"],
                    route["public_map_url"],
                    route["special_notice"],
                ),
            )

        for dept in SEED_DEPARTMENTS:
            conn.execute(
                """
                INSERT OR REPLACE INTO departments (
                    dept_name, aliases, campus, location, clinic_hours,
                    scope_summary, fee_policy_note, campus_warning
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dept["dept_name"],
                    dept["aliases"],
                    dept["campus"],
                    dept["location"],
                    dept["clinic_hours"],
                    dept["scope_summary"],
                    dept["fee_policy_note"],
                    dept["campus_warning"],
                ),
            )

    @staticmethod
    def _seed_demo_patients_and_records(conn: sqlite3.Connection, today: date | None = None) -> None:
        base_day = today or date.today()
        conn.executemany(
            """
            INSERT OR IGNORE INTO demo_patients (
                demo_card_no, patient_name, verify_code, demo_balance_yuan, card_status
            ) VALUES (?, ?, ?, ?, ?)
            """,
            SEED_DEMO_PATIENTS,
        )

        demo_appts = [
            ("WHUH-DEMO-1001", "心血管内科", (base_day - timedelta(days=14)).isoformat(), "已就诊（演示）", 30.0),
            ("WHUH-DEMO-1001", "老年病科", (base_day + timedelta(days=1)).isoformat(), "已预约（演示）", 15.0),
            ("WHUH-DEMO-1002", "内分泌科", (base_day - timedelta(days=7)).isoformat(), "已就诊（演示）", 30.0),
        ]
        conn.executemany(
            """
            INSERT OR IGNORE INTO demo_appointments (
                demo_card_no, dept_name, visit_date, status, demo_fee_yuan
            ) VALUES (?, ?, ?, ?, ?)
            """,
            demo_appts,
        )

        report_1001_items = [
            {"item": "总胆固醇（TC）", "value": "5.82", "unit": "mmol/L", "ref_range": "2.80–5.20", "flag": "偏高 ↑"},
            {"item": "低密度脂蛋白胆固醇（LDL-C）", "value": "3.68", "unit": "mmol/L", "ref_range": "0.00–3.37", "flag": "偏高 ↑"},
            {"item": "空腹血糖（GLU）", "value": "5.45", "unit": "mmol/L", "ref_range": "3.90–6.10", "flag": "正常"},
            {"item": "白细胞计数（WBC）", "value": "6.20", "unit": "10^9/L", "ref_range": "3.50–9.50", "flag": "正常"},
        ]
        report_1002_items = [
            {"item": "空腹血糖（GLU）", "value": "6.85", "unit": "mmol/L", "ref_range": "3.90–6.10", "flag": "偏高 ↑"},
            {"item": "糖化血红蛋白（HbA1c）", "value": "6.7", "unit": "%", "ref_range": "4.0–6.0", "flag": "偏高 ↑"},
            {"item": "促甲状腺激素（TSH）", "value": "2.15", "unit": "mIU/L", "ref_range": "0.27–4.20", "flag": "正常"},
        ]
        demo_reports = [
            (
                "WHUH-DEMO-1001",
                "血脂与常规生化检验报告（演示）",
                (base_day - timedelta(days=14)).isoformat(),
                json.dumps(report_1001_items, ensure_ascii=False),
                "提示：存在血脂相关演示指标高于参考范围，建议携带完整检验报告挂武汉协和医院主院区【心血管内科】或【老年病科】门诊，由执业医师结合病史综合评估（本系统不做诊断或用药建议）。",
            ),
            (
                "WHUH-DEMO-1002",
                "血糖与甲状腺功能检验报告（演示）",
                (base_day - timedelta(days=7)).isoformat(),
                json.dumps(report_1002_items, ensure_ascii=False),
                "提示：存在血糖相关演示指标高于参考范围，建议携带完整检验报告挂武汉协和医院主院区【内分泌科】门诊复查评估（本系统不做诊断或用药建议）。",
            ),
        ]
        conn.executemany(
            """
            INSERT OR IGNORE INTO demo_lab_reports (
                demo_card_no, report_title, report_date, items_json, followup_dept_guide
            ) VALUES (?, ?, ?, ?, ?)
            """,
            demo_reports,
        )

    @staticmethod
    def _deterministic_remaining(dept_name: str, target_date: str, time_period: str, doctor_title: str) -> int:
        """基于哈希生成确定性余号（普通号 3-12，专家号 1-6），同日同参数多次查询结果稳定一致。"""
        raw = f"{dept_name}|{target_date}|{time_period}|{doctor_title}".encode("utf-8")
        digest = int.from_bytes(hashlib.blake2b(raw, digest_size=4).digest(), "little")
        if "普通" in doctor_title:
            return 3 + (digest % 10)
        return 1 + (digest % 6)

    @classmethod
    def _ensure_rolling_demo_slots(cls, conn: sqlite3.Connection, today: date | None = None) -> int:
        base_day = today or date.today()
        today_iso = base_day.isoformat()
        conn.execute("DELETE FROM appointment_slots WHERE slot_date < ?", (today_iso,))

        dept_names = [d["dept_name"] for d in SEED_DEPARTMENTS]
        rows: list[tuple[str, str, str, str, str, int, float]] = []
        for dept_name in dept_names:
            for offset in range(7):
                slot_date = (base_day + timedelta(days=offset)).isoformat()
                for time_period in ("morning", "afternoon"):
                    for doctor_title, doctor_name, fee in DEMO_DOCTOR_TEMPLATES:
                        remaining = cls._deterministic_remaining(dept_name, slot_date, time_period, doctor_title)
                        rows.append(
                            (dept_name, slot_date, time_period, doctor_title, doctor_name, remaining, fee)
                        )

        conn.executemany(
            """
            INSERT OR IGNORE INTO appointment_slots (
                dept_name, slot_date, time_period, doctor_title, doctor_name,
                remaining_count, demo_fee_yuan
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        return len(rows)
