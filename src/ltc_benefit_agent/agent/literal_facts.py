"""從使用者原話擷取看得懂的欄位值。

這裡認定的值會蓋過模型填的參數，所以寧可少抓，也不要抓錯：

- 短句必須從頭到尾都看得懂，才採用裡面的值。
- 看不懂的短句若看得出在講哪一項，只放掉那一項；看不出在講什麼（例如「下個月才滿」
  「不對，是 75」），整句話和先前認定的值都放掉。
- 放掉的意思是交給模型：值不再蓋過模型，只在模型沒填時補上。看得出是在否定或更正
  某一項時，連補上都不做。因此不必逐一列舉更正、假設、申請中、過期等說法。
- 換成另一位家人時，從那則訊息重新開始；分不出在說誰時先問清楚（見 relatives.py）。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from .relatives import COMPANION, PERSON, Sentence, attribute, is_only_naming, people_in


# 欄位值：None 代表使用者明確說不知道（目前只用於正式 CMS）。
Facts = dict[str, Any]

CMS_FIELD = "official_cms_level"
WELFARE_FIELD = "welfare_category"
CAREGIVER_FIELD = "has_foreign_caregiver"
SPEND_FIELD = "planned_spend"
AGE_FIELD = "age"
NEED_FIELD = "has_functional_impairment"
DURATION_FIELD = "impairment_duration_months"
RESIDENCE_FIELD = "residence_status"

COPAY_FACT_FIELDS = (WELFARE_FIELD, CAREGIVER_FIELD, SPEND_FIELD)

_NUMBER = r"[\d一二兩三四五六七八九十百半幾多]"
_TIME_SPAN = (
    rf"{_NUMBER}個?(?:多|幾|半)?(?:天|日|週|周|星期|禮拜|月|年(?![級次生]))|個月|多年"
)

# 使用者有沒有說過某欄位的內容，用來判斷模型填的值有沒有根據。
# 比對前已去掉空白、全形字與「CMS 2 至 8 級」這類參考範圍；這裡不取值。
_EVIDENCE_PATTERNS: dict[str, re.Pattern[str]] = {
    AGE_FIELD: re.compile(
        rf"{_NUMBER}(?:足|多|幾)?歲|年次|出生|年生|年齡\D{{0,4}}\d"
        r"|今年(?:已經?|快|滿)?\d{2,3}(?!\d|年)|\d{2,3}y/?o",
        re.IGNORECASE,
    ),
    "indigenous": re.compile(
        r"原住民|原民|阿美|泰雅|排灣|布農|卑南|魯凱|鄒族|賽夏|雅美|達悟|邵族|噶瑪蘭|太魯閣"
        r"|撒奇萊雅|賽德克|拉阿魯哇|卡那卡那富|平埔"
    ),
    "has_disability_certificate": re.compile(
        r"身障|身心障礙|殘障|殘廢|[肢聽視智]障|手冊"
    ),
    "has_dementia_diagnosis": re.compile(r"失智|阿茲海默|癡呆|痴呆"),
    "is_pac_case": re.compile(r"PAC|急性後期|出院準備", re.IGNORECASE),
    NEED_FIELD: re.compile(
        r"失能|自理|(?:協助|幫忙|幫助)(?![^,。]{0,4}(?:申請|查|算|看|評|填|問|找))"
        r"|要人|人幫|人扶|人顧|攙扶|(?:需要|要|靠)[^,。]{0,3}照顧|臥床|癱|洗澡|穿衣|吃飯|餵"
        r"|走動|走路|起身|翻身|如廁|廁所|大小便|尿布|輪椅|行動"
        r"|自己(?:來|可以|能|做|處理|完成)|(?:可以|能)自己"
    ),
    DURATION_FIELD: re.compile(
        rf"{_TIME_SPAN}|(?:去年|前年|今年|上個?月|{_NUMBER}歲)[^,。]{{0,6}}"
        r"(?:中風|跌|摔|開始|發病|出院|住院|手術|受傷|就|起)"
    ),
    RESIDENCE_FIELD: re.compile(
        r"(?:同|一起|獨自|自己|一個人|1個人)住|[跟和與陪][^,。;!?]{0,8}住(?!院)"
        r"|住[^,。;!?院]{0,10}(?:家|房|公寓|大樓|住宅|透天|樓|社區|宅|厝)|家裡|家中|在家|居家"
        r"|自宅|自家|回家|[我她他女兒子]家(?!人|屬|族)|獨居|租屋|租房|機構|安養|安老|養護|養老"
        r"|療養|老人院|護理之家|護理中心|團體家屋|團屋|榮家|之家|長照中心"
    ),
    CMS_FIELD: re.compile(
        r"C\.?M\.?S[^,。;!?\d]{0,8}[2-8](?!\d)|[2-8二三四五六七八]級"
        r"|(?:評|核定|等級)[^,。;!?\d]{0,8}[2-8](?!\d|個|歲|年|月|天|次|分|萬|千|元)",
        re.IGNORECASE,
    ),
    WELFARE_FIELD: re.compile(r"低收|一般戶|一般家庭|第[一二三123]類|清寒"),
    CAREGIVER_FIELD: re.compile(
        r"外籍|外看|外勞|移工|看護|幫傭|印尼|越南|菲律賓|泰籍|外傭|[菲印]傭"
    ),
    SPEND_FIELD: re.compile(
        rf"(?:服務費|預計服務|費用|預算|額度)[^,。;!?\d]{{0,8}}\d|{_NUMBER}[萬千元塊]"
        rf"|每個?月[^,。;!?]{{0,8}}{_NUMBER}(?!少|\d*[次回趟天])"
    ),
}

# 話題有沒有碰到某欄位。比「有根據」寬，用來看系統問了什麼、使用者可能在改哪一項。
_TOPIC_PATTERNS: dict[str, re.Pattern[str]] = {
    **_EVIDENCE_PATTERNS,
    AGE_FIELD: re.compile(rf"年齡|年紀|幾歲|{_NUMBER}歲|出生|年次"),
    "has_dementia_diagnosis": re.compile(r"失智|阿茲海默|癡呆|痴呆|確診"),
    NEED_FIELD: re.compile(
        rf"{_EVIDENCE_PATTERNS[NEED_FIELD].pattern}|協助|幫忙|照顧|日常生活"
    ),
    DURATION_FIELD: re.compile(
        rf"{_EVIDENCE_PATTERNS[DURATION_FIELD].pattern}|多久|持續|多長時間"
    ),
    RESIDENCE_FIELD: re.compile(
        rf"{_EVIDENCE_PATTERNS[RESIDENCE_FIELD].pattern}|居住|住處|住哪|住在"
    ),
    CMS_FIELD: re.compile(
        r"C\.?M\.?S|等級|核定|評[估定級過]|複評|[2-8二三四五六七八]級", re.IGNORECASE
    ),
    WELFARE_FIELD: re.compile(
        rf"{_EVIDENCE_PATTERNS[WELFARE_FIELD].pattern}|福利|補助身[分份]|[哪幾]一?類"
    ),
    CAREGIVER_FIELD: re.compile(
        rf"{_EVIDENCE_PATTERNS[CAREGIVER_FIELD].pattern}|回國|逃跑"
    ),
    SPEND_FIELD: re.compile(
        rf"服務費|預計服務|費用|預算|額度|{_NUMBER}[萬千元塊]"
    ),
}
# 「現在都不能自己洗澡了」是在加強「需要協助」；做得到了才是改變。
_NO_LONGER_NEEDED = re.compile(
    r"(?:不用|不需要?|不必|無需)[^,。]{0,4}(?:協助|幫|扶|照顧|人)|(?<![不沒])(?:可以|能)自己|自己(?:可以|能)"
    r"|(?:好|恢復|進步|改善)(?:了|很多|不少)|[說講打記看弄搞填寫]錯|更正"
)
_CHANGE_CUE = re.compile(
    r"[不沒未非無錯]|更正|其實|取消|過期|回國|逃跑|結案|後來|改|變|搬|換"
    r"|住(?:進|在|到)?[^,。]{0,6}(?:機構|安養|養護|療養|老人院|之家|團體家屋|團屋)"
)

# 說到另一位家人的這些欄位，多半就是要評估他；住處則常常只是順口提到。
_DECIDING_FIELDS = frozenset({AGE_FIELD, NEED_FIELD})
_IGNORABLE_FIELDS = frozenset({RESIDENCE_FIELD})

# 直接說先前的值不對或已經失效：模型若再填同一個值，也不採用。
_RETRACTION_CUE = re.compile(
    r"[說講打記看弄搞填寫按]錯|更正|其實|不是|不對|錯[的了]|不算|取消|過期|失效|沒有了|回國|逃跑|改成|換成|搬"
)
# 「我媽還沒評估」：正式 CMS 還沒有結果。複評還沒做則不影響原本的等級。
_CMS_NOT_YET = re.compile(
    r"(?:還沒有?|尚未|還未|沒有?|未)(?:去|來|被|做|接受|申請|安排|正式|過|給|有)*"
    r"(?:評估?|核定|核|鑑定)(?!為|是|到)|(?:評估|核定|鑑定)(?:結果)?(?:還沒|尚未)"
)

# 介面勾選「同時顯示舊制」時附在訊息後面的指令，不是使用者說的話。
_INTERFACE_DIRECTIVE = re.compile(r"\[INTERFACE_[^\]]*\]")
# 「CMS 2 至 8 級」是參考範圍，不是任何人的等級，先拿掉再判讀。
_CMS_RANGE = re.compile(
    r"CMS(?:等級)?第?[2-8]級?(?:至|到|[-–—~])(?:CMS)?第?[2-8](?!\d|歲|年|個|月)級?"
    r"(?:的?(?:參考|額度)表?)?",
    re.IGNORECASE,
)
# 做得到、但有人幫忙更好，算不需要協助；做得到但很慢、希望有人幫，算需要協助。
_ALONE = r"(?:基本上)?(?:可以自己|自己可以)(?:進行|完成|做|來)?,?但是?"
_SETTLED_PHRASES = (
    (re.compile(rf"{_ALONE}如?果?有人(?:幫忙|幫助|協助)會?更好"), "不需要協助"),
    (re.compile(rf"{_ALONE}做?得?很慢,?希望有人(?:幫忙|幫助|協助)"), "需要協助"),
)
# 中文字之間、數字之間的空白可能是分隔，也可能什麼都不是，另外標記。
_GAP = "␠"
# 太長的短句不逐字比對，避免重複字拖慢服務。
_MAX_CLAUSE_LENGTH = 80

# 單純的請求或客套話，不影響同一句其他資料。
_HARMLESS_CLAUSE = re.compile(
    r"(?:請|問|我|想|要|可以|能|能不能|可不可以|是否|麻煩|幫忙?|替|來|先|只|知道|了解|告訴|一下|的"
    r"|家人|長輩|他)*(?:怎麼|如何)?(?:申請|試算|評估|補助|領多少|問)"
    r"(?:長照|長期照顧|補助|服務|什麼|多少|哪些|一下|看看)*(?:嗎|呢)?"
    r"|(?:好|好的|了解|知道了|謝謝你?|感謝|麻煩了|辛苦了|您好|你好|哈囉|不好意思|抱歉|對不起)[喔啊唷]?"
)
# 「想知道可以申請什麼」「只提供參考表與申請方式」：只在要求輸出，沒有帶任何資料。
_REQUEST_CLAUSE = re.compile(
    r"(?:請|只|想|要|可以|麻煩|幫我|先|直接)+(?:提供|告訴|給|列出|說明|知道|了解|看)\D*"
)
_CORRECTION_CLAUSE = re.compile(
    r"[^\d沒不是]{0,12}(?:有誤|(?:說|講|打|記|看|弄|搞|按|寫|填|算)錯)了?|更正(?:一下)?"
)
# 後半句帶著這些字時，多半在限定前面說的事，不能只看它自己的話題。
_QUALIFIER = re.compile(
    r"申請中|還在|在等|等(?:待|照|通|結)|過期|到期|取消|不對|錯|猜|仲介|只是|^(?:但|只|是)|不過|其實|才"
)
_PLAIN_DURATION = re.compile(
    rf"(?:已經?|大概|大約|約|持續|差不多|有|快)*{_NUMBER}+個?[多半]?(?:月|年)[多半]?(?:了|左右)*"
)
_MAX_HARMLESS_LENGTH = 30

UNSURE_WORDS = (
    r"不知道|不清楚|不確定|不曉得|不太?記得|忘記|忘了|沒印象|不一定|不太(?:知道|清楚|確定)"
)
# 整句只有「不知道」，沒有說是哪一項。
_ONLY_UNSURE = re.compile(
    rf"(?:我|這個|這些|這題|都|也|還|真的|目前|其實|可能|有點|就)*(?:{UNSURE_WORDS})"
    r"(?:這個|這些)?[耶欸啊喔呢了]*"
)
# 單獨成句的「需要」「是」「沒有」，是在回答沒有點名的那一項。
_BARE_YES = re.compile(r"(?:對|嗯|是|是的|有|要|會|需要)[啊喔的了耶呀]?")
_BARE_NO = re.compile(
    r"(?:不|否|無|不是|沒有|沒|不會|不要|不需要|不用)[啊喔的了耶呀]?"
)
# 「其他都沒有」「以上皆非」：一次回答剩下的全部項目。
_ALL_ITEMS = re.compile(
    r"(?:都|皆|全部?|其他的?|其餘的?|以上|這些|通通|統統)(?:都|皆|全|也|應該)*"
    r"(?:沒有?|不是|無|否|非|有|是|需要|不需要)[啊喔的了耶呀]?$"
)

_CMS_NAME = r"(?:正式|核定)?(?:的)?CMS(?:等級|級數)?"

# 依序嘗試；整個短句必須由這些寫法接起來，才採用裡面的值。
_ATOMS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE))
    for name, pattern in (
        ("gap", _GAP),
        # 正式 CMS
        (
            "cms_unknown",
            r"(?:還沒有?|尚未|沒有|未曾|未)(?:接受|進行|做|取得|獲得|有)?過?(?:正式)?"
            r"CMS(?:評估|等級|結果)?"
            r"|(?:還沒有?|尚未|沒有|未曾|未|沒)(?:接受|進行|做|被)?過?"
            r"(?:照管中心|照管專員|照專)(?:的|來)?(?:評估|核定)過?"
            rf"|(?:不知道|不清楚|不確定)(?:自己)?(?:有沒有|是否有)?{_CMS_NAME}"
            rf"|{_CMS_NAME}(?:我|本人)?(?:還|目前)?"
            r"(?:未知|不知道|不清楚|不確定|尚未評估|未評估|尚未核定)",
        ),
        ("cms_level", rf"{_CMS_NAME}(?:是|為|:)?第?([2-8])(?:級)?(?![\d.])"),
        ("neutral", r"(?:請)?(?:不要|不得|請勿)(?:推估|猜測|猜|臆測)(?:正式)?(?:CMS)?(?:等級)?"),
        # 服務費；後面若還接「萬、次、小時」等字，整句就不會被採用
        (
            "spend",
            r"(?:這個月|每個?月)?(?:預計)?(?:每個?月)?的?服務費用?(?:是|為|:|約)?"
            r"(\d{1,3}(?:,\d{3})+|\d+)(?![\d,])(?:元|塊錢?)?"
            r"|(?:每個?月)?預計(?:服務|花|用)?(\d{1,3}(?:,\d{3})+|\d+)元",
        ),
        # 住處
        ("not_institution", r"(?:沒有?|不是|不)(?:住在?)?(?:住宿式(?:長照)?機構|機構)"),
        ("not_group_home", r"(?:沒有?|不是|不)(?:住在?)?團體家屋"),
        ("institution", r"住(?:在|進)住宿式(?:長照)?機構"),
        ("group_home", r"住(?:在|進)團體家屋"),
        (
            "home",
            r"住在?(?:自己的?)?家[裡中]|住在?(?:自己的?家|自家)|獨居"
            r"|[和跟與](?:我們?|家人|先生|太太|老公|老婆|爸爸|媽媽|爸媽|父母|兒子|女兒|子女|孩子|媳婦"
            r"|孫子|孫女)(?:一起|同)?住(?:在一起)?"
            r"|(?:自己|獨自|一個人|1個人)住"
            r"(?:在?[^不沒機養護安院]{0,8}(?:套房|公寓|住宅|透天|大樓))?",
        ),
        # 生活協助需求與持續時間
        ("no_need", r"都?(?:不需要|無需)(?:他人)?協助"),
        ("need", r"生活協助需求|(?:日常)?(?:生活)?都?需要(?:他人|生活)?協助|失能"),
        ("weak_need", r"需求"),
        ("activity", r"洗澡|穿衣服?|吃飯|起身走動|起身|走動|走路|如廁|上廁所"),
        (
            "duration",
            r"已?經?(?:持續|只有|大約|大概|約)?(?:(\d{1,2})年(?:又)?)?(\d{1,3})個月(?!前|後)"
            r"|已?經?(?:持續|只有|大約|大概|約)?(\d{1,2})(年|天|日|週|周|星期)(?!前|後)",
        ),
        # 身分
        ("age", r"(?:年齡(?:是|:)?|剛滿)?(\d{1,3})歲(?!以|時|的時|那|起|才|後|前|左)"),
        ("indigenous", r"原住民(?:身[分份])?"),
        ("disability", r"(?:身心障礙|身障|殘障)(?:證明|手冊)?"),
        ("dementia_confirmed", r"(?:經?醫[師生])?已?確診(?:為|有)?失智症?者?"),
        ("dementia_diagnosis", r"失智症?的?診斷"),
        ("dementia", r"失智症?"),
        (
            "pac",
            r"(?:出院準備)?PAC(?:\(急性後期(?:整合)?照護\))?(?:個案)?"
            r"|急性後期(?:整合)?照護(?:個案)?",
        ),
        (
            "caregiver",
            r"(?:外籍|(?:印尼|越南|菲律賓|泰國|印|越|菲|泰)籍?的?)(?:家庭)?看護工?|外看",
        ),
        # 福利類別
        (
            "welfare_name",
            r"(?:(?:長照|福利)?(?:身[分份]|類別)(?:是|為|:)?)?(?:長照)?"
            r"(中低收(?:入戶?)?|低收(?:入戶?)?|一般戶)",
        ),
        (
            "welfare_class",
            r"((?:長照|福利)(?:身[分份]|類別)?(?:是|為|:)?)?第([一二三123])類",
        ),
        # 肯定、否定與連接
        ("reset", r"但(?!是)|並且|而且|[且並又,]"),
        ("separator", r"[、/或及和與跟也]"),
        ("all", r"[都皆均]"),
        ("no", r"(?:不是|並非|沒有|沒|不具有?|無|非|否)(?:領有|領|聘僱|雇用|僱用|聘請|聘|請)?"),
        (
            "yes",
            r"(?:上個?月|最近|剛剛?|上週|這個?月)?(?:有|已經?)?(?:聘請?|請|雇|僱)了(?:[一1]?[位個名])?"
            r"|(?:領有|具有|聘僱|雇用|僱用|聘請|是|有)(?:聘僱|雇用|僱用|聘請|聘|請)?",
        ),
        ("colon", r":"),
        (
            "filler",
            rf"實際資料:?|屬於?|我們家?|我?的?家人|長輩|個案|我?的?(?:{PERSON})|她|他"
            r"|今年|現在|目前|後來|已經?|先[用以]|來?算$"
            r"|(?:剛剛?)?查到了?|照管中心|核定|一般身[分份]"
            r"|(?:請)?(?:用|依|以)?(?:2022|2026)?年?(?:舊制|現制)(?:來)?(?:看|評估|試算)?"
            r"|另外|還有|更正(?:一下)?:?|了$",
        ),
    )
)

_BOOLEAN_ATOMS = {
    "indigenous": "indigenous",
    "disability": "has_disability_certificate",
    "dementia_confirmed": "has_dementia_diagnosis",
    "dementia_diagnosis": "has_dementia_diagnosis",
    "dementia": "has_dementia_diagnosis",
    "pac": "is_pac_case",
    "caregiver": CAREGIVER_FIELD,
}
# 前面可以直接接「不是／沒有」的詞；「不是 CMS 4」「不是不需要協助」都交給模型。
_WELFARE_ATOMS = {"welfare_name", "welfare_class"}
_NEGATABLE = {*_BOOLEAN_ATOMS, *_WELFARE_ATOMS}
# 帶有值、又不是「有沒有某身分」的詞。
_VALUE_ATOMS = {
    "cms_level", "cms_unknown", "spend", "home", "institution", "group_home",
    "need", "no_need", "weak_need", "duration", "age", "welfare_name", "welfare_class",
}  # fmt: skip
_WELFARE_NAMES = {"中低收": "SECOND", "低收": "FIRST", "一般戶": "THIRD"}
_WELFARE_CLASSES = {
    "一": "FIRST", "1": "FIRST",
    "二": "SECOND", "2": "SECOND",
    "三": "THIRD", "3": "THIRD",
}  # fmt: skip
# 身心障礙證明和健保也有「第幾類」；沒寫「福利」時，要和 CMS、看護或服務費一起出現，
# 而且同一句沒有說領有證明。
_COPAY_CONTEXT = re.compile(r"CMS|外籍|外看|服務費|預計服務", re.IGNORECASE)
_COST_CONTEXT = re.compile(r"外籍|外看|服務費|預計服務")
_OTHER_CLASS_CONTEXT = re.compile(r"障|手冊|證明|健保|傷病|[輕中重極]度")
_NEGATED_CLAUSE = re.compile(r"(?:沒有?|無|不是|非)[^,。;]*")
_DAYS_PER_UNIT = {"天": 1, "日": 1, "週": 7, "周": 7, "星期": 7}
_MAX_AGE = 120
_MAX_YEARS = 60
_MAX_SPEND_DIGITS = 7


@dataclass(frozen=True, slots=True)
class _Not:
    """使用者只排除了某個值，沒有說是哪一個。"""

    value: Any


@dataclass(frozen=True, slots=True)
class _Pending:
    """問清楚是哪一位之前，先放著的話。"""

    text: str
    person: str | None  # None：資料忽然不同，不知道是更正還是換了人
    choices: tuple[str, ...] = ()  # 第一則就提到好幾位，要先選一位


@dataclass(frozen=True, slots=True)
class CaseFacts:
    """逐則讀完使用者訊息後的結果。"""

    # 可以蓋過模型的值：說出來之後，後面的話也全都看得懂。
    certain: Facts = field(default_factory=dict)
    # 只屬於最新一則訊息：直接說出的值，以及不能再沿用的欄位和被否定的值
    # （None 代表否定的就是先前那個值；欄位在 retracted 裡才算明確否定）。
    stated: Facts = field(default_factory=dict)
    withdrawn: Facts = field(default_factory=dict)
    retracted: frozenset[str] = frozenset()
    switched_person: bool = False
    # 最新一則訊息裡，可以當作模型填值根據的話。
    heard: str = ""
    # 分不出在說誰時要先問的問題；問到之前不能往下做。
    question: str = ""
    pending: _Pending | None = None
    need_known: bool = False
    has_case: bool = False
    seen: frozenset[str] = frozenset()  # 評估過的人
    age: int | None = None
    person: str | None = None


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", _INTERFACE_DIRECTIVE.sub("", text))
    text = re.sub(
        r"(?<=[一-鿿])[ \t]+(?=[一-鿿])|(?<=\d)[ \t]+(?=\d)", _GAP, text
    )
    text = _CMS_RANGE.sub("", re.sub(r"[ \t]+", "", text))
    for pattern, meaning in _SETTLED_PHRASES:
        text = pattern.sub(meaning, text)
    return text


def _sentences(text: str) -> list[Sentence]:
    """切成句子，每句再依逗號切成短句；數字之間的逗號不切。"""

    sentences: list[Sentence] = []
    for part in re.finditer(r"([^。;!?\n]*)([。;!?\n]|$)", text):
        clauses = [
            clause
            for clause in re.split(r",(?!(?<=\d,)(?=\d))", part.group(1))
            if clause.strip(_GAP)
        ]
        if clauses:
            sentences.append((clauses, part.group(2) == "?"))
        elif part.group(2) == "?" and sentences:
            sentences[-1] = (sentences[-1][0], True)
    return sentences


_QUESTION_CUE = re.compile(
    r"[嗎呢]$|多少|什麼|甚麼|怎麼|為何|如何|如果|假如|要是|的話|有沒有|是不是|會不會|能不能|是否"
)


def _tokenize(clause: str) -> list[tuple[str, re.Match[str]]] | None:
    if len(clause) > _MAX_CLAUSE_LENGTH:
        return None
    tokens: list[tuple[str, re.Match[str]]] = []
    position = 0
    while position < len(clause):
        for name, pattern in _ATOMS:
            match = pattern.match(clause, position)
            if match is not None and match.end() > position:
                tokens.append((name, match))
                position = match.end()
                break
        else:
            return None
    return tokens


def _duration_months(match: re.Match[str]) -> int | None:
    years, months, value, unit = match.groups()
    if months is not None:
        total = int(years or 0) * 12 + int(months)
    elif unit == "年":
        total = int(value) * 12
    else:
        total = int(value) * _DAYS_PER_UNIT[unit] // 30
        if total == 0 and "持續" not in match.group(0):
            return None  # 「需要協助 3 天」可能是指每週 3 天
    return total if total <= _MAX_YEARS * 12 else None


def _read_value(
    name: str, match: re.Match[str], sentence: str, *, other_class: bool
) -> tuple[str, Any] | None:
    """讀出「帶有值的詞」；超出合理範圍或類別不明時回傳 None。"""

    if name == "cms_level":
        return CMS_FIELD, int(match.group(1))
    if name == "cms_unknown":
        return CMS_FIELD, None
    if name == "spend":
        digits = (match[1] or match[2]).replace(",", "")
        return (SPEND_FIELD, int(digits)) if len(digits) <= _MAX_SPEND_DIGITS else None
    if name == "age":
        age = int(match.group(1))
        return (AGE_FIELD, age) if 0 < age <= _MAX_AGE else None
    if name == "home":
        return RESIDENCE_FIELD, "COMMUNITY"
    if name == "institution":
        return RESIDENCE_FIELD, "RESIDENTIAL_INSTITUTION"
    if name == "group_home":
        return RESIDENCE_FIELD, "GROUP_HOME"
    if name == "duration":
        months = _duration_months(match)
        return None if months is None else (DURATION_FIELD, months)
    if name == "welfare_name":
        return WELFARE_FIELD, _WELFARE_NAMES[re.sub(r"入戶?$", "", match.group(1))]
    if name == "welfare_class":
        if match.group(1) is None and (
            other_class or not _COPAY_CONTEXT.search(sentence)
        ):
            return None
        return WELFARE_FIELD, _WELFARE_CLASSES[match.group(2)]
    raise AssertionError(name)


def _parse_clause(
    clause: str,
    *,
    sentence: str = "",
    need_known: bool = False,
    other_class: bool = False,
) -> list[tuple[str, Any]] | None:
    """回傳短句裡的欄位值；有任何看不懂或有歧義的地方就回傳 None。"""

    tokens = _tokenize(clause)
    if tokens is None:
        return None
    names = [name for name, _ in tokens]
    present = set(names)
    facts: list[tuple[str, Any]] = []
    pending: list[tuple[str, str]] = []  # 還不知道是肯定或否定的身分
    polarity: bool | None = None
    direct = False  # 肯定或否定詞就在前一個字
    shared_no = False  # 「不是 A、B」：B 沿用前面的否定

    def settle(value: bool, items: list[tuple[str, str]]) -> bool:
        for name, text in items:
            # 「有失智」不等於已確診，「有身障」也不等於領有證明。
            if value and (
                name == "dementia"
                or (name == "disability" and not re.search("證明|手冊", text))
            ):
                return False
            facts.append((_BOOLEAN_ATOMS[name], value))
        return True

    for index, (name, match) in enumerate(tokens):
        before = names[index - 1] if index else ""
        after = names[index + 1] if index + 1 < len(names) else ""
        at_end = after in {"", "separator", "gap", "reset"}

        if name in {"yes", "no"}:
            value = name == "yes"
            follows_item = before in _BOOLEAN_ATOMS or (
                before in {"gap", "colon"}
                and index >= 2
                and names[index - 2] in _BOOLEAN_ATOMS
            )
            if at_end:
                # 「身障沒有」「原住民：無」「A、B 都沒有」；接不到任何身分就看不懂。
                if not pending or not (follows_item or before == "all"):
                    return None
                count = len(pending) if before == "all" else 1
                if not settle(value, pending[-count:]):
                    return None
                del pending[-count:]
                polarity = None
            elif (before in _BOOLEAN_ATOMS or before in {"all", "colon", "yes", "no"}) or (
                after not in (_NEGATABLE if not value else _NEGATABLE | _VALUE_ATOMS)
            ):
                return None
            else:
                polarity, direct = value, True
                continue
        elif name in _BOOLEAN_ATOMS:
            item = (name, match.group(0))
            if polarity is None:
                # 「沒有身障 原住民」分不清是兩件事還是一串否定。
                if (
                    before == "gap"
                    and name in {"indigenous", "pac"}
                    and index >= 3
                    and names[index - 2] in _BOOLEAN_ATOMS
                    and names[index - 3] == "no"
                ):
                    return None
                pending.append(item)
            else:
                if not polarity and not direct:
                    if name == "dementia_confirmed":
                        return None  # 「沒有身障、確診失智」多半是兩件事
                    shared_no = True
                if not settle(polarity, [item]):
                    return None
        elif name in {"need", "no_need"}:
            polarity = None
            if name == "need":
                facts.append((NEED_FIELD, True))
            elif "activity" not in present:
                facts.append((NEED_FIELD, False))
        elif name in _VALUE_ATOMS and name != "weak_need":
            if name == "duration" and not ({"need", "weak_need"} & set(names[:index])):
                alone = set(names[:index]) <= {"filler"}
                if not (alone and need_known and "持續" in match.group(0)):
                    return None
            fact = _read_value(
                name, match, sentence or clause, other_class=other_class
            )
            if fact is None:
                return None
            if polarity is False and name in _WELFARE_ATOMS:
                # 「不是低收入戶」只排除一類，不能反推是哪一類。
                if not direct and not _WELFARE_ATOMS & set(names[:index]):
                    return None
                facts.append((WELFARE_FIELD, _Not(fact[1])))
            else:
                facts.append(fact)
                polarity = None
        elif name == "not_institution":
            facts.append((RESIDENCE_FIELD, _Not("RESIDENTIAL_INSTITUTION")))
        elif name == "not_group_home":
            facts.append((RESIDENCE_FIELD, _Not("GROUP_HOME")))
        elif name in {"reset", "gap"}:
            polarity = None
        elif name == "all" and after not in {"yes", "no"}:
            return None
        direct = False

    if shared_no and present & _VALUE_ATOMS:
        return None
    if "weak_need" in present and "duration" not in present:
        return None
    if "activity" in present and not {"need", "no_need"} & present:
        return None
    if present & _WELFARE_ATOMS and present & {
        "disability", "dementia", "pac", "indigenous",
    }:  # fmt: skip
        return None
    for name, _ in pending:
        # 沒寫「是」的「原住民」「PAC 個案」可能只是欄位名稱，和年齡一起出現才採用。
        if name != "dementia_confirmed" and not (
            name in {"indigenous", "pac"} and "age" in present
        ):
            return None
        facts.append((_BOOLEAN_ATOMS[name], True))
    return facts


def _is_harmless(clause: str) -> bool:
    if len(clause) > _MAX_HARMLESS_LENGTH:
        return False
    # 稱謂先換成「他」，避免重複的字反覆比對。
    return bool(_HARMLESS_CLAUSE.fullmatch(re.sub(PERSON, "他", clause))) or (
        bool(_REQUEST_CLAUSE.fullmatch(clause))
        and _topics(clause) <= {CMS_FIELD, SPEND_FIELD}
    )


def _is_bare_answer(clause: str) -> bool:
    """「沒有」「都不是」「不知道」：只跟系統剛問的欄位有關。"""

    return len(clause) <= _MAX_HARMLESS_LENGTH and bool(
        _BARE_YES.fullmatch(clause)
        or _BARE_NO.fullmatch(clause)
        or _ONLY_UNSURE.fullmatch(clause)
        or re.fullmatch(rf"(?:{_ALL_ITEMS.pattern})", clause)
    )


@dataclass(slots=True)
class _Sentence:
    """一句話的判讀結果。"""

    facts: list[tuple[str, Any]] = field(default_factory=list)
    # 談到但看不懂的欄位，交給模型。
    unclear: set[str] = field(default_factory=set)
    # 看不懂、又明顯在否定或更正的欄位；retracted 是直接說先前的值不對。
    withdrawn: set[str] = field(default_factory=set)
    retracted: set[str] = field(default_factory=set)
    # 「我媽還沒評估」：不論前面說過幾級，現在就是沒有正式 CMS。
    no_cms_yet: bool = False
    # 有短句看不出在講哪一項，先前的值可能也被改了。
    lost: bool = False


def _parse_sentence(
    clauses: list[str],
    is_question: bool,
    *,
    asked: set[str],
    need_known: bool,
    other_class: bool,
) -> _Sentence:
    result = _Sentence()
    facts: list[tuple[str, Any]] = []
    sentence = ",".join(clauses)
    corrects = any(_CORRECTION_CLAUSE.fullmatch(clause) for clause in clauses)
    is_polite = False
    spoken = 0
    for clause in clauses:
        if _is_harmless(clause):
            is_polite = True
            continue
        if is_only_naming(clause):
            continue
        if _CORRECTION_CLAUSE.fullmatch(clause):
            result.withdrawn |= _topics(clause)  # 「年齡打錯了」；後面重說的會再補上
            result.retracted |= _topics(clause)
            continue
        parsed = _parse_clause(
            clause, sentence=sentence, need_known=need_known, other_class=other_class
        )
        if parsed is not None:
            spoken += 1
            facts.extend(parsed)
            need_known = need_known or any(name == NEED_FIELD for name, _ in parsed)
            continue
        if _is_bare_answer(clause):
            result.unclear |= asked
            continue
        topics = _topics(clause)
        if (
            CMS_FIELD in topics
            and _CMS_NOT_YET.search(clause)
            and not _EVIDENCE_PATTERNS[CMS_FIELD].search(clause)
        ):
            result.no_cms_yet = True
            topics.discard(CMS_FIELD)
            if not topics:
                continue
        if topics and not _QUESTION_CUE.search(clause):
            changed = topics if corrects or _CHANGE_CUE.search(clause) else set()
            if NEED_FIELD in changed and not _NO_LONGER_NEEDED.search(clause):
                changed = changed - {NEED_FIELD}
            result.withdrawn |= changed
            if corrects or _RETRACTION_CUE.search(clause):
                result.retracted |= changed
        result.unclear |= topics
        need_known = need_known or NEED_FIELD in topics
        if (
            not topics
            or _QUALIFIER.search(clause)
            or (
                topics == {DURATION_FIELD}
                and not (need_known and _PLAIN_DURATION.fullmatch(clause))
            )
        ):
            result.lost = True

    is_hypothetical = is_question and not _is_harmless(clauses[-1])
    if is_hypothetical and not re.search(r"\d", clauses[-1]):
        result.lost, dropped = False, True  # 「要等多久？」沒有改變任何資料
    else:
        dropped = result.lost or is_hypothetical
    if corrects and not spoken and not (result.unclear or result.withdrawn):
        result.lost = dropped = True  # 只說「我講錯了」，不知道是哪一項
    if is_polite and spoken == 1 and {name for name, _ in facts} == {NEED_FIELD}:
        dropped = True  # 「不需要協助，謝謝」是在回絕系統，不是描述家人
    if dropped:
        result.unclear |= {name for name, _ in facts}
        if not is_hypothetical:
            # 「不對，不是一般戶」：前面看不懂，排除的那個值還是要拿掉。
            result.facts = [item for item in facts if isinstance(item[1], _Not)]
    else:
        result.facts = [item for item in facts if item[0] not in result.unclear]
    return result


def _topics(text: str) -> set[str]:
    return {name for name, pattern in _TOPIC_PATTERNS.items() if pattern.search(text)}


def _ask_who(current: str | None, others: tuple[str, ...]) -> str:
    if current is None:
        return (
            f"你提到了{'和'.join(others)}。一次只能評估一位，請先選一位，"
            f"例如回答「{others[0]}」，再說他的年齡和需要協助的情況。"
        )
    other = others[0]
    return (
        f"你提到了{other}。目前評估的是{current}，要改成評估{other}嗎？"
        f"請回答「{current}」或「{other}」；改成{other}的話，會從頭開始，不沿用{current}的資料。"
    )


# 回答「是同一位」和「換了人」的說法；「不是同一個人」「不是換人」要先判斷。
_NOT_SAME = re.compile(r"(?:不是|不同|並非|非|不)(?:是)?(?:同一|一樣|原本|原來)|不同[一位個]?的?人")
_NOT_NEW = re.compile(r"(?:不是|沒有?|不用|不要|不必|別|不)(?:要|是)?(?:換|另|別|改)|同一[位個人]")
_NEW_PERSON = re.compile(r"換|另[一外]?[位個]|別人|其他人|新的(?:人|家人|一位)")
_SAME_PERSON = re.compile(
    r"更正|原本|原來|還是|一樣|[說講打記看弄搞填寫按]錯|正確|才對|生日|^(?:是|應該是|他是|她是)?\d+歲"
)
_REFUSES = re.compile(
    r"^不|不[用要是必]|先不|沒有?(?:要|想|打算)|別|只是|順便|隨口|繼續|算了|^沒(?!錯)|^否|^no$",
    re.IGNORECASE,
)
_AGREES = re.compile(
    r"(?:對|是|好|要|嗯|可以|沒錯|確定|ok|的|啊|喔|謝謝|[,。!])+", re.IGNORECASE
)
# 回答年齡問題時，說的是先前的還是這次的，以及說它對或錯。
_FIRST_VALUE = r"(?:前面|原本|原來|先前|之前|第一次|一開始|舊)(?!那位|那個人|同)"
_NEW_VALUE = r"(?:後面|後來|這次|新)(?!那位|那個人|同)"
_KEEPS_FIRST = re.compile(
    r"(?:先|就|都)*(?:不|別|沒有?)(?:要|用|必|需要)?(?:再)?(?:改|更正|變|更改)(?:了|喔|吧)?"
)
_SAYS_CORRECTED = re.compile(
    r"(?:我要|是|就是|只是|這是|要)?更正(?:年齡|一下)?(?:了|喔|啦)?|(?:都?是)?同一[位個]?人?"
    r"|(?:不是|沒有?|不用|不要|不必)換(?:人|一位)?|(?:她|他)?(?:剛|才)?(?:生日過了|過生日|過完生日)了?"
)
_RIGHT = r"(?:才?是?(?:對|正確)的?|沒錯|沒有錯)(?:了|喔|啦)?"
_MISTAKEN = r"(?:是|才是|才)?(?:我|剛剛?)?(?:[說講打記看弄搞填寫按算]?錯的?|不對|不正確)(?:了|喔|啦)?"
_AGE_CORRECTION = re.compile(
    r"更正|改成|應該|才對|不是|其實|[說講打記看弄搞填寫按]錯|^(?:是|他是|她是)"
)


def _ages(text: str) -> list[str]:
    return re.findall(r"(?<!\d)(\d{1,3})(?=歲|[^\d級個年月天元]|$)", text)


def _refused_people(text: str) -> set[str]:
    return {
        name
        for clause in re.split(r"[,。;!?\n]", text)
        if _REFUSES.search(clause)
        for name in people_in(clause)
    }


def _corrects_age(text: str, previous: CaseFacts, pending: _Pending) -> bool | None:
    """這次的年齡才對回傳 True，先前的才對回傳 False。

    「對，78 是去年的」這類說法容易讀反，所以只收整句都清楚的回答；有任何一句提到年齡
    卻看不懂，或前後矛盾，就回傳 None 再問一次。
    """

    old = str(previous.age) if previous.age is not None else "(?!)"
    new = "|".join(_ages(pending.text)) or "(?!)"
    age = r"(?:年齡)?(?:{0})歲?"
    named = r"(?:{0})(?:那個|說|講|打|寫|填)?的?(?:年齡|數字|資料)?"
    first = rf"(?:{age.format(old)}|{named.format(_FIRST_VALUE)})"
    latest = rf"(?:{age.format(new)}|{named.format(_NEW_VALUE)})"
    lead = r"(?:應該|其實|確定|還是|就是|維持|改成|改|她|他|今年|現在|剛滿|已經|是)*"

    def says(clause: str, right: str, wrong: str) -> bool:
        """這句說 right 才對，或說 wrong 不對。"""

        return any(
            re.fullmatch(pattern, clause)
            for pattern in (
                rf"{lead}{right}(?:{_RIGHT}|了)?",
                rf"{wrong}{_MISTAKEN}",
                rf"不是{wrong}(?:啦|喔)?",
                rf"不是{wrong}(?:而)?是{right}",
                rf"{lead}{right}(?:而)?不是{wrong}",
                rf"{wrong}(?:要|應該)?(?:改成|改為|更正為|更正成){right}",
            )
        )

    votes: set[bool] = set()
    for clause in re.split(r"[,。;!?\n]", text):
        if not clause or clause == "不對":
            continue
        kept = re.sub(rf"(?:成|為)?{latest}$", "", clause)
        if _KEEPS_FIRST.fullmatch(kept) or says(clause, first, latest):
            votes.add(False)
        elif (
            _AGREES.fullmatch(clause)
            or _SAYS_CORRECTED.fullmatch(clause)
            or says(clause, latest, first)
        ):
            votes.add(True)
        elif not _topics(clause) - {AGE_FIELD} or re.search(f"{first}|{latest}", clause):
            return None
    return votes.pop() if len(votes) == 1 else None


def _answers_who(text: str, previous: CaseFacts, pending: _Pending) -> bool | None:
    """使用者回答是不是換了人；看不出來時回傳 None。"""

    names = people_in(text)
    if _NOT_SAME.search(text):
        return True
    refused = _refused_people(text)
    wanted = [name for name in names if name not in refused]
    if pending.person in wanted and previous.person not in wanted:
        return True
    if previous.person in wanted and pending.person not in wanted:
        return False
    if wanted:
        chosen = re.search(rf"(?:先|是|要|評估|算)(?:評估|算|看)*(?:我的?)?({PERSON})", text)
        return None if chosen is None else people_in(chosen.group(1)) == [pending.person]
    if refused:
        return pending.person not in refused
    if _NOT_NEW.search(text) or _REFUSES.search(text) or _SAME_PERSON.search(text):
        return False
    return True if _NEW_PERSON.search(text) or _AGREES.fullmatch(text) else None


# 前面說的全部不算；整個短句都在說這件事才算，「年齡打錯了」只更正那一項。
_START_OVER = re.compile(
    r"(?:以上|前面|剛才|剛剛|之前|這些)?(?:我?[說講打填]?的|資料|這些)*(?:全部|全|都|通通|資料)+"
    r"(?:是)?(?:[說講打記看弄搞填寫]?錯了?|不對|不算)了?"
    r"|(?:請|我們?|想|要|麻煩|那|就)*(?:重新(?:來|開始)|重來|從頭(?:來|開始))(?:過|一次|一遍|吧|好|了)*"
)
_OTHERS_DATA = re.compile(
    rf"(?:以上|剛才|剛剛|前面|之前|這些)[^,。]{{0,6}}(?<!不)是(?:我們?的?)?({PERSON})的(?:資料|情況|狀況|數字)?$"
)


def _starts_over(clause: str, person: str | None) -> bool:
    if _START_OVER.fullmatch(clause):
        return True
    match = _OTHERS_DATA.search(clause)
    return bool(match and person and person not in people_in(match.group(1)))


_START_OVER_REPLY = (
    "好，前面的資料都不用了。請重新說要評估的是哪一位、他的年齡，以及需要協助的情況。"
)


def _keep_asking(previous: CaseFacts) -> CaseFacts:
    question = previous.question
    if not question.startswith(_ASK_AGAIN):
        question = _ASK_AGAIN + question
    return replace(
        previous, question=question, stated={}, withdrawn={},
        retracted=frozenset(), switched_person=False, heard="",
    )  # fmt: skip


_ASK_AGAIN = "我還沒看懂你的回答，這一則先沒有採用。"


def read_message(
    previous: CaseFacts, text: str, *, asked: Iterable[str] = ()
) -> CaseFacts:
    """讀一則使用者訊息，回傳更新後的結果；asked 是系統剛問的欄位。"""

    answer = _normalize(text)
    parts = [part for part in re.split(r"[,。;!?\n]", answer) if part]
    if (previous.has_case or previous.pending) and any(
        _starts_over(part, previous.person) for part in parts
    ):
        rest = "。".join(
            part for part in parts
            if not _starts_over(part, previous.person) and re.search(r"\d", part)
        )  # fmt: skip
        fresh = _read(CaseFacts(), rest, asked=set())
        return replace(
            fresh,
            switched_person=True,
            question=fresh.question or ("" if rest else _START_OVER_REPLY),
        )

    pending = previous.pending
    if pending is None:
        return _read(previous, answer, asked=set(asked))

    # 「爸爸」「更正」這種短答只是在回答是哪一位；其他內容接著讀。
    rest = "" if len(answer) <= 12 and not re.search(r"\d", answer) else answer
    if pending.choices:
        refused = _refused_people(answer)
        named = [
            name for name in people_in(answer)
            if name in pending.choices and name not in refused
        ]  # fmt: skip
        left = [name for name in pending.choices if name not in refused]
        if not named and refused and len(left) == 1:
            named = left
        if not named and re.search("第[一1]", answer):
            named = [pending.choices[0]]
        if not named and re.search("第[二2]", answer):
            named = [pending.choices[1]]
        if len(set(named)) != 1:
            return _keep_asking(previous)
        return _read(
            CaseFacts(),
            "\n".join(filter(None, (pending.text, rest))),
            asked=set(asked),
            is_confirmed=True,
            prefer=named[0],
        )

    is_new: bool | None
    if pending.person is None:
        # 問的是「更正」還是「換人」：只收清楚的回答，其他都再問一次。
        others = [name for name in people_in(answer) if name != previous.person]
        if (
            _NOT_SAME.search(answer)
            or (_NEW_PERSON.search(answer) and not _NOT_NEW.search(answer))
            or (others and previous.person is not None)
        ):
            is_new = True
        else:
            corrects = _corrects_age(answer, previous, pending)
            is_new = None if corrects is None else False
            # 年齡已經回答完，不再重讀；同一則的其他新資料照常讀。
            rest = "。".join(
                part for part in parts
                if _topics(part) - {AGE_FIELD}
            )  # fmt: skip
            if corrects is False:
                kept_case = replace(
                    previous, pending=None, question="", stated={}, withdrawn={},
                    retracted=frozenset(), switched_person=False, heard="",
                )  # fmt: skip
                return _read(kept_case, rest, asked=set(asked)) if rest else kept_case
    else:
        is_new = _answers_who(answer, previous, pending)
    if is_new is None:
        return _keep_asking(previous)  # 沒有回答清楚就再問，不猜
    previous = replace(previous, pending=None, question="")
    if is_new is False:
        kept = pending.text if pending.person is None else ""
        # 「不要改成爸爸」已經回答完，不再把那個稱謂當成新的內容。
        if pending.person is not None and not re.search(r"\d", rest):
            rest = ""
        combined = "\n".join(filter(None, (kept, rest)))
        return _read(previous, combined, asked=set(asked), is_confirmed=True)
    # 換了人就從頭開始，不混用兩個人的資料。
    combined = "\n".join(filter(None, (pending.text, rest)))
    named = [name for name in people_in(answer) if name != previous.person]
    started = _read(
        CaseFacts(
            person=pending.person or next(iter(named), None),
            seen=previous.seen,
        ),
        combined,
        asked=set(asked),
        is_confirmed=True,
    )
    return replace(started, switched_person=True)


def _read(
    previous: CaseFacts,
    normalized: str,
    *,
    asked: set[str],
    is_confirmed: bool = False,
    prefer: str | None = None,
) -> CaseFacts:
    said = attribute(
        _sentences(normalized),
        previous.person,
        _topics,
        deciding=_DECIDING_FIELDS,
        ignorable=_IGNORABLE_FIELDS,
        has_case=previous.has_case,
        seen=previous.seen,
        prefer=prefer,
    )
    seen = previous.seen | {name for name in (previous.person, said.person) if name}
    is_first_name = previous.person is None and previous.has_case and said.person
    if said.switched:
        previous = CaseFacts(person=said.person)
    certain = dict(previous.certain)
    stated: Facts = {}
    withdrawn: Facts = {}
    retracted: set[str] = set()
    disputed: set[str] = set()
    need_known = previous.need_known
    # 「第一類」也可能是身心障礙證明的類別；剛問過福利身分時才確定是在回答它。
    other_class = bool(
        _OTHER_CLASS_CONTEXT.search(_NEGATED_CLAUSE.sub("", normalized))
    )
    has_certificate = (
        certain.get("has_disability_certificate") is True and WELFARE_FIELD not in asked
    )

    for clauses, is_question in said.sentences:
        sentence = _parse_sentence(
            clauses,
            is_question,
            asked=asked,
            need_known=need_known,
            other_class=other_class
            or (has_certificate and not _COST_CONTEXT.search(",".join(clauses))),
        )
        if sentence.lost:
            certain.clear()
        for name in sentence.unclear:
            certain.pop(name, None)
        for name in sentence.withdrawn:
            stated.pop(name, None)
            certain.pop(name, None)
            withdrawn.setdefault(name, None)
        retracted |= sentence.retracted
        for name, value in sentence.facts:
            if isinstance(value, _Not):
                if name not in stated and certain.get(name, value.value) == value.value:
                    withdrawn[name] = value.value
                    retracted.add(name)
                    certain.pop(name, None)
            elif is_question and certain.get(name, value) != value:
                # 「CMS 5 級，可以補助多少？」：和已知的不同，多半是假設。
                certain.pop(name)
            elif name in disputed or stated.get(name, value) != value:
                # 同一則前後不一致，分不清哪個才對。
                disputed.add(name)
                withdrawn.setdefault(name, None)
                certain.pop(name, None)
                stated.pop(name, None)
            else:
                stated[name] = certain[name] = value
                withdrawn.pop(name, None)
        if sentence.no_cms_yet:
            stated[CMS_FIELD] = certain[CMS_FIELD] = None
            withdrawn.pop(CMS_FIELD, None)
        # 看不懂的話後面接著「持續 3 天」，可能在講別的事。
        need_known = not sentence.lost and (
            need_known or any(name == NEED_FIELD for name, _ in sentence.facts)
        )

    # 先前沒說是誰，現在才說出稱謂，資料又和前面不同：可能是另一位。
    differs = (
        is_first_name
        and not said.switched
        and any(
            value is not None and previous.certain.get(name, value) != value
            for name, value in stated.items()
        )
    )
    if differs and not is_confirmed:
        return replace(
            previous,
            stated={},
            withdrawn={},
            retracted=frozenset(),
            switched_person=False,
            heard="",
            pending=_Pending(text=normalized, person=None),
            question=(
                f"這次說的是{said.person}，資料和先前的不同。先前說的也是{said.person}嗎？"
                "是同一位、要更正的話請回答「更正」；是另一位請回答「換人」。"
            ),
        )

    new_age = stated.get(AGE_FIELD)
    if (
        not is_confirmed
        and not (new_age is None or previous.age in {None, new_age})
        and not any(
            _AGE_CORRECTION.search(clause)
            for clauses, _ in said.sentences
            for clause in clauses
        )
    ):
        return replace(
            previous,
            stated={},
            withdrawn={},
            retracted=frozenset(),
            switched_person=said.switched,
            heard="",
            pending=_Pending(text=normalized, person=None),
            question=(
                f"先前說的年齡是 {previous.age} 歲，這次是 {new_age} 歲。"
                f"是同一位、要更正成 {new_age} 歲嗎？請回答「是」或「換人」；"
                f"先前的 {previous.age} 歲才對的話，請回答「不變」。"
            ),
        )
    heard = _join([*said.sentences, *said.hints])
    is_unclear = bool(said.others)
    return CaseFacts(
        certain=certain,
        stated=stated,
        withdrawn=withdrawn,
        retracted=frozenset(retracted & withdrawn.keys()),
        switched_person=said.switched,
        heard=heard,
        question=_ask_who(said.person, said.others) if is_unclear else "",
        pending=(
            _Pending(text=_join(said.about_other), person=said.others[0])
            if is_unclear and said.person is not None
            else _Pending(text=normalized, person=None, choices=said.others)
            if is_unclear
            else None
        ),
        has_case=previous.has_case or bool(_topics(heard)),
        need_known=need_known or previous.need_known,
        seen=seen,
        age=None if AGE_FIELD in withdrawn else stated.get(AGE_FIELD, previous.age),
        person=said.person,
    )


def _join(sentences: list[Sentence]) -> str:
    return "".join(
        ",".join(clauses) + ("?" if is_question else "。")
        for clauses, is_question in sentences
    ).replace(_GAP, " ")


def read_messages(texts: Iterable[str], start: Facts | None = None) -> CaseFacts:
    """依序讀完所有使用者訊息。"""

    start = start or {}
    case = CaseFacts(certain=dict(start), need_known=NEED_FIELD in start)
    for text in texts:
        case = read_message(case, text)
    return case


def collect_facts(texts: Iterable[str], start: Facts | None = None) -> Facts:
    """只取可以蓋過模型的值。"""

    return dict(read_messages(texts, start).certain)


def _compact(text: str) -> str:
    text = unicodedata.normalize("NFKC", _INTERFACE_DIRECTIVE.sub("", text))
    return _CMS_RANGE.sub("", re.sub(r"[ \t]+", "", text).replace("\n", "。"))


_REQUEST_CUE = re.compile(r"[?]|請(?:先|再)?(?:問|提供|補充|告訴|回答|說明)")
_BOOLEAN_FIELDS = frozenset({*_BOOLEAN_ATOMS.values(), NEED_FIELD})
_NUMBER_FIELDS = frozenset({AGE_FIELD, DURATION_FIELD, CMS_FIELD, SPEND_FIELD})
_NUMBER_ANSWER = re.compile(
    r"(?:大概|大約|約|快|應該|今年|已經|是|第|他|她)*"
    r"(?:\d{1,7}|[一二兩三四五六七八九十百半幾]{1,4})(歲|個?月|年|級|元|塊|萬|千)?[多半左右了]*"
)
# 「78歲」只回答年齡；沒有單位的數字才可能是在回答剛問的任何一項。
_FIELD_BY_UNIT = {
    "歲": AGE_FIELD, "月": DURATION_FIELD, "個月": DURATION_FIELD, "年": DURATION_FIELD,
    "級": CMS_FIELD, "元": SPEND_FIELD, "塊": SPEND_FIELD, "萬": SPEND_FIELD, "千": SPEND_FIELD,
}  # fmt: skip
# 「不用了，謝謝」不是在回答有沒有某種身分。
_NOT_NEEDED = re.compile(r"不(?:用|需要|會|要)")


# 「1.否 2.否 3.有 4.否」「否、否、否、否」：依序回答每一項。
_LISTED_ANSWERS = re.compile(
    r"(?:[、/(]?\d{0,2}[.、:)]?(?:不是|沒有|是|否|有|無|沒)){2,}"
)


def asked_fields(question: str, labels: dict[str, str]) -> set[str]:
    """系統上一則訊息問了哪些欄位；只看有在發問的句子。"""

    text = _compact(question)
    asked = {name for name, label in labels.items() if _compact(label) in text}
    is_list = False  # 「請提供以下資料：」後面逐行列出的項目
    for sentence in re.findall(r"[^。;!?]*[。;!?]?", text):
        if is_list or _REQUEST_CUE.search(sentence):
            asked |= _topics(sentence)
            is_list = is_list or bool(re.search(r":。?$|以下", sentence))
    return asked


def read_reply(reply: str, asked: set[str]) -> tuple[set[str], set[str]]:
    """回傳這則回覆（有內容可採用的欄位, 使用者說不知道的欄位）。"""

    text = _compact(reply)
    clauses = [clause for clause in re.split(r"[,。;!?]", text) if clause]
    unsure: set[str] = set()
    given: set[str] = set()  # 「CMS 4，但我不清楚 CMS 是什麼意思」已經給了數字
    vague = False
    for clause in clauses:
        named = _topics(clause)
        if not re.search(UNSURE_WORDS, clause):
            given |= {
                name for name in _NUMBER_FIELDS if _EVIDENCE_PATTERNS[name].search(clause)
            }
        elif named:
            unsure |= named
        elif _ONLY_UNSURE.fullmatch(clause):
            vague = True
    unsure -= given
    # 「第 N 類」可能是身心障礙類別，有提到證明時不算福利類別。
    known = {name for name, pattern in _EVIDENCE_PATTERNS.items() if pattern.search(text)}
    if (
        WELFARE_FIELD in known
        and _OTHER_CLASS_CONTEXT.search(_NEGATED_CLAUSE.sub("", text))
        and not re.search("福利|低收|一般戶|清寒", text)
    ):
        known.discard(WELFARE_FIELD)
    known -= unsure
    open_fields = asked - known - unsure
    if vague:
        return known, unsure | open_fields
    choices = open_fields & _BOOLEAN_FIELDS
    # 已經點名其中幾項時，單獨的「沒有」多半是在講那幾項。
    named_choice = bool(known & asked & _BOOLEAN_FIELDS)
    answered: set[str] = set()
    for clause in clauses:
        if len(clause) > _MAX_HARMLESS_LENGTH:
            continue
        is_yes = bool(_BARE_YES.fullmatch(clause))
        if _ALL_ITEMS.search(clause) or _LISTED_ANSWERS.fullmatch(clause):
            answered |= choices
        elif not named_choice and (
            _BARE_NO.fullmatch(clause) or (is_yes and len(choices) == 1)
        ):
            answered |= choices & {NEED_FIELD} if _NOT_NEEDED.match(clause) else choices
        elif is_yes and asked == {RESIDENCE_FIELD}:
            answered.add(RESIDENCE_FIELD)
        elif clause in {"一般", "普通"}:
            answered |= open_fields & {WELFARE_FIELD}
        elif number := _NUMBER_ANSWER.fullmatch(clause):
            unit = number.group(1)
            fields = {_FIELD_BY_UNIT[unit]} if unit else _NUMBER_FIELDS
            answered |= open_fields & fields
    return known | answered, unsure


__all__ = [
    "AGE_FIELD",
    "CAREGIVER_FIELD",
    "CMS_FIELD",
    "COPAY_FACT_FIELDS",
    "CaseFacts",
    "DURATION_FIELD",
    "NEED_FIELD",
    "RESIDENCE_FIELD",
    "SPEND_FIELD",
    "WELFARE_FIELD",
    "asked_fields",
    "collect_facts",
    "read_message",
    "read_messages",
    "read_reply",
]
