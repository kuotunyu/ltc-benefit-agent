"""記住使用者有沒有聘外籍看護、外籍幫傭，以及領哪些津貼。

這些事會改變額度（30%）或福利類別，又常常分好幾則訊息才說完，所以和其他欄位分開記：

- 每一項只看緊鄰它的「有／沒有」，「有外籍幫傭但沒有外籍看護」是兩件事。
- 緊鄰的字以外，整句也都要是認得的字才下結論；「請外籍看護太貴了」不是在說有。
- 說得不清楚（以前有、只說「幫傭」、只說「老人津貼」）就記成 None，由呼叫端直接問。
- 說過「有」之後，只有接下來的話都看得懂、又沒有否定或結束的意思才沿用，否則再問一次。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from .relatives import PERSON as _ANY_PERSON
from .relatives import Sentence, people_in


# 稱呼裡有「爸」也有「爸爸」；放進可重複的規則時不能回頭換拆法，否則一長串疊字會算不完。
PERSON = f"(?>{_ANY_PERSON})"

# 值：True 有、False 沒有、None 說過但不清楚，要再問；沒有這個鍵代表沒提過。
# any 是只回答「有」，不知道是哪一項；third 是說過自己是一般戶，但和津貼矛盾。
Aids = dict[str, bool | None]

_FOREIGN = r"(?:外籍|外國籍?|(?:印尼|越南|菲律賓|泰國|印|越|菲|泰)籍?)的?"
_ITEMS = (
    (
        "caregiver",
        rf"{_FOREIGN}(?:家庭)?看護工?|外看|外籍勞工|外勞|移工"
        r"|(?:外籍)?中階(?:技術)?(?:人力)?的?(?:家庭)?看護工?|家庭看護技術(?:工作|人力)?",
    ),
    ("helper", rf"{_FOREIGN}(?:家庭)?(?:幫傭|女傭|家傭|傭人)|外傭|[菲印泰越]傭"),
    ("foreigner", rf"{_FOREIGN}(?:阿姨|保[母姆]|幫手|監護工)"),  # 不知道算不算幫傭
    ("special", r"(?:中低收?(?:入戶?)?老人)?特照津貼"),
    (
        "disability",
        r"(?:身心障礙|身障|殘障)者?的?(?:生活)?(?:費用?)?(?:補助|津貼|補貼)[費金款]?",
    ),
    ("senior", r"(?:中低收?(?:入戶?)?的?)?老人(?:生活)?(?:津貼|補助|補貼)"),
    ("money", r"生活(?:津貼|補助|補貼)[費金款]?"),  # 沒說是哪一種
    # 以下只用來分段，不記錄。
    ("maid", r"(?:家庭)?幫傭"),
    ("other", r"看護工?|中?低收入?戶?|一般戶|證明|手冊"),
)
_ITEM = re.compile("|".join(f"(?P<{name}>{pattern})" for name, pattern in _ITEMS))
ALLOWANCE_NAME = re.compile(
    "|".join(pattern for name, pattern in _ITEMS if name in {"special", "disability", "senior", "money"})
)
AID_NAMES = "|".join(
    pattern for name, pattern in _ITEMS if name in {"helper", "foreigner", "special", "disability", "senior"}
)
# 「老人津貼」可能是敬老或老農津貼，「身障補助」可能是輔具補助；寫出全名才算數。
_EXACT_ALLOWANCE = re.compile(r"生活|中低")
_OTHER_ALLOWANCE = re.compile(r"敬老|老農|國民年金|國保|勞保|老人年金|老年年金|榮民|重陽")

_SPLIT = re.compile(r"[,。;!?\n␠]|不但|但是?|可是|不過|然後|而且|而|並且|另外|還有(?!$|[,。;!?啊喔啦的]|在?請|在?領)|所以|只是")
_LISTED = re.compile(r"(?:[、/和或跟及與]|以及|還是)+(?:是|有)?")
_VERB = r"(?:領有|領取|領到|領著?|拿到?|請到?|聘[請僱雇用]?|[雇僱]用?)"
_COUNT = r"(?:了|著|過|任何|什麼|這種|[一1兩2]?[個位名]|的是|的)*"
_NO = re.compile(
    rf"(?:(?:沒有?|未|無|不|並?非)(?:再|有|在|是|曾|繼續|去|用|需要|必|想要?)*(?:{_VERB}|申請到|符合(?:領取)?)?"
    rf"|(?:停掉?了?|取消了?)(?:領)?){_COUNT}$"
)
_YES = re.compile(rf"(?>有在?|正在?|在|都|固定)*(?:{_VERB}|申請到|符合(?:領取)?|有|是){_COUNT}$")
_SAYS_HAVE = re.compile(rf"(?:有|正)在?(?:{_VERB}|申請到?)?{_COUNT}$|領有$")
# 假設、打算和詢問：不是在說現在的情況。
_SUPPOSING = re.compile(r"如果|假如|假設|要是|的話|有沒有|是不是|會不會|是否|能不能|可不可以")
_NOT_YET = re.compile(
    r"申請(?!到)|想(?!到|起|補充|更正|說|問|請問|知道)|考慮(?!到)|打算|準備|預計|將|可以|(?<![失功])能(?=領|請|申)"
    r"|會(?=請|聘|雇|僱|領|有)|下個?[月週周]|明年|之後|以後|要(?=請|聘|雇|僱)|需要|怎麼|如何"
)
_PAST = re.compile(r"以前|之前|曾|去年|前年|原本|本來|過去|[請領聘雇僱有]過")
# 「鄰居有請外傭」說的不是這一家。
_OUTSIDERS = re.compile(r"鄰居|朋友|同事|親戚|別人|人家|室友|隔壁|醫院|病房|養護|安養|機構")
# 接在前一項後面的短句：「現在有了」「還在申請」「下個月才來」。
_NOT_STARTED = re.compile(r"申請中|還在|審核|還沒|尚未|下個?[月週]|明年|之後|才(?:會|要|來|開始)")
_APPLYING = re.compile(r"^(?:還|正)?在?(?:申請|審核|等)")
_UNSURE = re.compile(r"好像|可能|應該|不確定|不知道|不清楚|不曉得|忘")
_ENDED = re.compile(
    r"^(?>她|他|在|也|都|已經?|現在|目前|後來|早就?|就|上個?[月週周]|去年|今年|前?幾天|昨天|這個月)*"
    r"(?:沒有?(?:了|再|繼續|領|請|在|做|$)|不(?:再|領|做(?!照|家|飯)|請|在|用)|停|被?取消|到期|過期|回國(?!休|請假|探親|過年|放假)|離職|辭"
    r"|逃跑|跑掉|走了|離開)"
)
_WORKING = re.compile(rf"^(?:目前|現在|正|每天)*(?:在|會|來|有)?(?:幫忙?|協助|照[顧護]|顧|煮|住|{_VERB})")
_HAS_AFTER = re.compile(r"^(?:都|是|:)*(有|沒有?|無)(?:領|請)?[的了喔啊]?$")
_JUST_NAMED = re.compile(rf"(?:我們?|他|她|家裡?|目前|現在|是|有|的|:|{PERSON})*")

# 「離職了，後來又請一個」：走了一位不代表現在沒有。
_REPLACED = re.compile(r"又[請聘雇僱來有換]|再[請聘雇僱找]|換了?[一1新個]|換人|新的|新[請來聘]|補了|接手|遞補")
# 「外籍看護不在的時候」「沒有做家事」：不是離職。
_AWAY = re.compile(r"(?:不|沒有?)(?:在|做)(?!了|職)")
# 描述有沒有請人、有沒有領津貼時常見的字；出現別的字就不下結論。
_PLAIN_VOCABULARY = """
我們 我 她 他 您 本人 自己 長輩 老人家 家裡 家中 家人 家
目前 現在 已經 已 最近 後來 開始 一直 固定 還 仍 也 都 就 又 早 剛 才 從 起 前 上個 上週 上周 上星期 這個
去年 今年 前年 昨天 今天 幾 天 年 月 日 週 周 初 底 全天 小時 白天 晚上 每
更正 其實 只 說錯 講錯 記錯 搞錯 弄錯 打錯 寫錯 填錯 對 抱歉 不好意思 忘記 忘了 說 補充 一下
有 沒 無 未 不 是 非 並 真的 根本 從來 曾 正 在 再 繼續 用 需要 必 因為 所以 而且
請 聘 雇 僱 領 取 拿 到 申請到 符合 資格 一 二 兩 位 個 名 任何 什麼 這種 這些 這 那 的 著 了 過
失能 想到 做 幫忙 幫 協助 照顧 照護 顧 煮 住 同住 一起 跟 和 來 喔 啊 啦 耶 呀 嗯
離職 回國 跑掉 逃跑 走 離開 停 掉 取消 到期 過期 辭 職
元 塊 錢 金額 較 比較 高 低 級 第 款 大約 約 左右 或 及 與 以及 還是
"""
_PLAIN_WORDS = re.compile(
    "|".join(sorted({*_ANY_PERSON.split("|"), *_PLAIN_VOCABULARY.split()}, key=len, reverse=True))
    + r"|[()、:/\d.\s]+"
)
_FOREIGN_ANSWER = re.compile(
    r"(?:她|他|是|請的|籍|人|的)*(?:外籍|外國|印尼|越南|菲律賓|泰國)(?:籍|人|的|啊|喔)*"
)
_QUALIFIES = re.compile(r"(?:她|他|我們?|是|有|已|已經|確認|可以)*(?:符合(?:領取)?的?(?:資格|條件)?|有資格)(?:的|喔|啊)?")
_NEGATIVE = re.compile(r"不|沒|無|未")
_OVER = re.compile(
    r"走|離|停|跑|辭|取消|過期|到期|回國|曾|過$|過了|到(?:了|前|上|去|今|昨|這|\d|[幾一二兩]|$)"
)
# 沒有指名是哪一項，但聽得出先前說的可能已經不同。
_CHANGED = re.compile(
    r"辭|離職|跑了|跑掉|逃[跑逸]|走了|期滿|約滿|到期|解[約聘僱雇]|回國|回去了|換了?(?:人|[一1新][個位]?)"
    r"|換成|改(?:[請由聘]|用(?![現新舊目2]))|轉走|雇主|台灣|臺灣|台籍|本國|沒有才對|是沒有"
    r"|停[了掉發]|取消|沒有?通?過|領不到|資格沒"
)

_LOCAL = r"(?:台灣|臺灣|台籍|本國|本地|鐘點)(?:籍|人)?的?"
_LOCAL_LEFT = re.compile(rf"{_LOCAL}$")
_IS_LOCAL = re.compile(rf"(?:不是|非|沒有?)外籍(?:的|人)?$|(?:是|為){_LOCAL}$|^{_LOCAL}$")
_NO_FOREIGNER = re.compile(r"沒有?(?:請|聘)?外籍的?$")
_TAKEN_OVER = re.compile(r"(?:改|換|現在)[^,]{0,4}(?:我|家人|自己)[^,]{0,4}(?:照[顧護]|顧)")
_LEFT_WORK = re.compile(r"回國(?!休|請假|探親|過年|放假)|逃跑|離職|跑掉")

_LEAD = rf"(?>其實|真的|他|她|我們?|{PERSON}|現在|目前|後來|已經?|早就?|去年|今年|就|都|也|根本|並)*"
_DENIES_MONEY = re.compile(
    rf"{_LEAD}(?:沒有?|不|未)(?:再|在|有)*(?:領|拿)(?:到|過|了|任何|什麼|這些|那些|這個|那個|這種)*"
    r"(?:生活)?(?:津貼|補助費?|錢)?[了啦喔的啊]*"
    rf"|{_LEAD}(?:沒有?|無)(?:任何|什麼|這些)?(?:生活)?(?:津貼|補助費?)[了啦喔的啊]*"
)
_DENIES_WORKER = re.compile(rf"{_LEAD}(?:沒有?|不|未)(?:再|在|有)*(?:請|聘|雇|僱)(?:了|人)*[啦喔的啊]*")
_DENIES_LAST = re.compile(rf"{_LEAD}(?:沒有?|不)(?:再|在|有)*[了啦喔]*")
_CONFIRMS_LAST = re.compile(r"(?:現在|目前|後來|最近|已經)+(?:又|也|才)?有(?:領|請)?[了啦喔]*")
_BARE_YES = re.compile(r"(?:還是|目前|現在|一樣|當然|已經|嗯|我們|我家|家裡|目前還|現在還|一直都?|還|仍然?)?(?:對|嗯|是|有的?有|有|都有)(?:啊|了|啦|哦|欸|唷|耶|的|喔|呀|領|請|在領|在請)*")
_BARE_NO = re.compile(r"(?:還是|目前|現在|一樣|真的|並|從來|我們|我家|家裡|現在還|目前還|還|先)?(?:否|無|沒有?(?:要|打算|想要?)請|不(?:會|想|打算)?請|不是|沒有?|都?沒有?|都不是|以上皆非|都無)(?:任何一項|這種|啊|啦|哦|唷|呢|的|喔|呀|耶|欸|領|請過?|聘)*")
_MEANT = re.compile(r"(?:說|領|指)的是")
_MISTAKEN = re.compile(r"[說講打記看弄搞填寫]錯|不對|更正")

# 句子在說別的事或在提問時，出現這些字仍可能是在說看護走了。
_GONE = re.compile(
    r"離開|離職|走[了掉]|跑[了掉]|逃[跑逸]|辭|解[約聘僱雇]|期滿|約滿|到期|結束|續[約聘]"
    r"|回(?:國|去|來|家鄉|老家|印尼|越南|菲律賓|泰國)|沒有?(?:再|人|在|繼續)*(?:請|聘|雇|僱|來|續|做(?!家))"
    r"|不(?:再|繼續)?(?:請|聘|雇|僱|續|做了|在了|用了|見了?)|請不|換|改(?:[請由聘]|用(?![現新舊目2]))|[做請]到"
    r"|看護.*[不沒未]|[不沒未].*看護|台灣|臺灣|台籍|本國|(?:改|換|是|只有|只剩)[^,]{0,4}居服員"
)
# 改由家人照顧：看護可能不在了；但特別照顧津貼正是發給自己照顧的家人。
_FAMILY_CARE = re.compile(
    rf"(?:{PERSON}|我們?|家人|自己)(?>來|在|也|都|自己|親自|負責|輪流)*(?:照[顧護]|顧)"
)
_SMALL_TALK = re.compile(
    r"沒有?(?:問題|要改|別的|其他|錯|變)|不用改|不錯|不好意思|沒想到|要不要|看不懂|沒辦法|收到|沒事|打擾|送出|一樣|不是\d|謝|麻煩|請問|請[先再直重給告協]|幫我|想[問知請]|好的?$|好[啊喔吧]|確認|沒問題|沒錯|沒關係|可以了?$"
    r"|報告|試算|計算|算|草稿|產生|核准|發布|更正|[說講打記看弄搞填寫]錯|不對|你好|您好|哈囉|新制|舊制|現制|規定|家事|煮飯|做飯|打掃|陪"
    r"|一般戶|[一二三123]類|低收|清寒|證明|手冊|津貼|補助"
)
_LENGTH = re.compile(r"[\d一二兩三四五六七八九十幾多半快滿約]+個?(?:年|月|週|周|天|日|星期|禮拜)多?|持續|這樣|禮拜|星期")
_MAY_CORRECT = re.compile(r"[有沒無不未請聘僱雇領人家她他走來]")
_NO_WORKER = re.compile(r"(?:沒有?|不|未|無)(?:再|有|是|要|想|用|需要|請|聘|雇|僱)*(?:外籍|看護)")
_LOCAL_WORKER = re.compile(r"(?:台灣|臺灣|台籍|本國|本地|鐘點)(?:籍|人)?的?看護")

_SETS_A_NUMBER = re.compile(r"換成(?=(?:CMS)?\d+(?:級|元|塊))")  # 「換成6級」不是換看護

_QUOTA = ("caregiver", "helper", "special", "any")
_MONEY = ("disability", "senior", "special")


def quota_answer(aids: Aids) -> bool | None:
    """額度是不是 30%；None 代表說得不清楚，要再問。沒提過視為沒有。"""

    values = [aids.get(name, False) for name in _QUOTA]
    return True if True in values else None if None in values else False


def allowance_answer(aids: Aids) -> bool | None:
    """有沒有領生活津貼或生活補助；有領的人不會是第三類。

    特別照顧津貼只發給已領中低收入老人生活津貼的家庭（老人福利法第 12 條）。
    """

    if any(aids.get(name) is True for name in _MONEY):
        return True
    return None if None in (aids.get("disability", False), aids.get("senior", False)) else False


def forget_who_receives(text: str) -> str:
    """特別照顧津貼發給照顧長輩的家人；「姊姊有領」說的還是這位長輩的情況。"""

    text = re.sub(rf"({_FOREIGN})阿姨", r"\1保母", text)  # 「印尼阿姨」不是親戚
    text = re.sub(r"(看護工?|外勞|幫傭|外傭)(也沒有?領)", r"\1,\2", text)
    text = re.sub(r"特照(?:津貼|補助)*(?:費用?|金)?", "特照津貼", text)
    return re.sub(
        rf"(?:我們?)?(?:家)?的?(?:{PERSON}|照顧者)"
        r"(?=(?>每個?月|目前|現在|也|都|有|在|沒有?|是|已經?)*(?:領有?|拿|申請)[^,。;!?]{0,8}特照津貼)",
        lambda match: match[0] if _OUTSIDERS.search(match[0]) else "家人",  # 「鄰居有領」和這一家無關
        text,
    )


def _is_plain(left: str, right: str, answer: bool | None) -> bool:
    """整句都是認得的字，而且沒有別的否定或結束，才能照字面下結論。

    answer 是要下的結論；None 代表只是提到，沒有要改變什麼。
    """

    if _PLAIN_WORDS.sub("", left) or _PLAIN_WORDS.sub("", right):
        return False
    left = left.replace("不好意思", "")
    if answer is not False:  # 「沒錢請」「請了一年就沒請了」「請到上個月」都不是現在有
        return not (_NEGATIVE.search(left) or _NEGATIVE.search(right) or _OVER.search(right))
    if _NO.search(left):  # 「沒有外籍看護我照顧不來」：後面另有轉折
        is_single = len(_NEGATIVE.findall(left)) == 1
        return is_single and not (_NEGATIVE.search(right) or _OVER.search(right))
    return not (_NEGATIVE.search(left) or _AWAY.search(right) or "又" in right)


def _judge(left: str, right: str, *, is_question: bool, is_vague: bool, asked: bool) -> bool | str | None:
    """True／False；None 要再問；"skip" 沒有在說現況；"mention" 只是提到。"""

    if _SUPPOSING.search(left) or _SUPPOSING.search(right) or (
        _APPLYING.search(right) or _OUTSIDERS.search(left)
    ):
        return "skip"
    after = _HAS_AFTER.search(right)
    if after is not None and not _NO.search(left):
        answer = after.group(1) == "有"
    elif _ENDED.search(right):
        answer = False
    elif _NO.search(left):
        answer = False
    elif _YES.search(left) or (_WORKING.search(right) and not _NOT_YET.search(left)):
        answer = True
    elif asked and _JUST_NAMED.fullmatch(left) and not right.strip("的喔啊"):
        answer = True  # 剛問過，只回答「外籍幫傭」
    else:
        return "skip" if _NOT_YET.search(left) or is_question else "mention"
    if answer and _NOT_YET.search(left):
        return None if _SAYS_HAVE.search(left) else "skip"
    if _PAST.search(left) and "開始" not in left:
        return None
    if is_question:
        return None if answer else "skip"
    if _UNSURE.search(left):
        return None
    return None if answer and is_vague else answer


def _is_list(segment: str, items: list[re.Match[str]]) -> bool:
    """各項之間只有「和、或」，前面沒有別的話。"""

    gaps = [segment[a.end() : b.start()] for a, b in zip(items, items[1:], strict=False)]
    return not segment[: items[0].start()] and all(
        not gap or _LISTED.fullmatch(gap) for gap in gaps
    )


def _segments(sentences: Iterable[Sentence], is_hint: bool) -> list[tuple[str, bool, bool]]:
    found: list[tuple[str, bool, bool]] = []
    for clauses, is_question in sentences:
        for index, clause in enumerate(clauses):
            asks = is_question and index == len(clauses) - 1
            asks = asks or bool(re.search(r"[嗎呢]$|多少", clause))
            found += [(part, asks, is_hint) for part in _SPLIT.split(clause) if part]
    return found


def read_aids(
    sentences: Iterable[Sentence],
    previous: Aids,
    *,
    hints: Iterable[Sentence] = (),
    only: frozenset[str] | None = None,
    quota_asked: bool = False,
    is_legacy_question: bool = False,
    money_asked: bool = False,
    is_money_question: bool = False,
    nothing_asked: bool = False,
    special_pending: bool = False,
) -> Aids:
    """讀一則訊息，回傳更新後的紀錄。

    hints 是夾雜照顧者的句子，津貼不一定是這位長輩領的；only 限定只讀哪些項目；
    quota_asked、money_asked 是系統剛問過的問題；is_money_question 代表只問了有沒有領，
    is_legacy_question 代表問的是舊制（不含外籍幫傭），nothing_asked 代表沒有在等任何回答；
    special_pending 代表先前提過特別照顧津貼、還不確定有沒有領。
    """

    aids = dict(previous)
    segments = _segments(sentences, False) + _segments(hints, True)
    seen: list[str] = []  # 這一則讀到的項目，依出現順序
    is_local = has_foreign_helper = False
    answer: bool | None = None
    for segment, asks, unsure_whose in segments:
        items = list(_ITEM.finditer(segment))
        verdict: bool | str | None = "skip"
        end = 0
        for index, item in enumerate(items):
            left = segment[end : item.start()]
            end = item.end()
            is_last = index + 1 == len(items)
            right = segment[end:] if is_last else segment[end : items[index + 1].start()]
            if not is_last:  # 「有外傭沒有外籍看護」：後面的「沒有」屬於下一項
                right = _NO.sub("", right) if _NO.search(right) else _YES.sub("", right)
            name = str(item.lastgroup)
            whole = segment[: item.start()] if index == 0 else left
            is_vague = (
                name in {"disability", "senior", "money"}
                and not is_money_question
                and (name == "money" or not _EXACT_ALLOWANCE.search(item[0]))
            )
            if index and _LISTED.fullmatch(left) and not _ENDED.search(right):
                pass  # 「沒有外籍看護或外籍幫傭」：沿用前一項的有或沒有
            else:
                if name == "maid":
                    is_vague = aids.get("helper") is not True
                    if _LOCAL_LEFT.search(left):
                        is_local = is_local or not _NO.search(_LOCAL_LEFT.sub("", left))
                        continue
                    if _IS_LOCAL.search(right):
                        is_local = True
                        continue
                verdict = _judge(
                    whole, right, is_question=asks, is_vague=is_vague,
                    asked=(quota_asked if name in _QUOTA else money_asked)
                    and name != "maid" and len(items) == 1,
                )  # fmt: skip
                if isinstance(verdict, bool) and not _is_plain(whole, right, verdict):
                    verdict = None
            if name == "money":
                if verdict is False:
                    aids.update({n: False for n in _MONEY if n not in seen})
                    continue
                if verdict is None and allowance_answer(aids):
                    continue
            name = {"maid": "helper", "foreigner": "helper", "money": "disability"}.get(name, name)
            if item.lastgroup == "foreigner":
                verdict = None
            if name == "other" or (only is not None and name not in only):
                continue
            if name in {"disability", "senior"} and unsure_whose and verdict is True:
                verdict = None
            if verdict in {"skip", "mention"}:
                # 不是在說有沒有。沒有疑問時才保留先前的答案，其他一律再問，不沿用也不讓模型猜。
                known = aids.get(name)
                if name in {"caregiver", "helper"}:
                    is_plan = _NOT_YET.search(whole) and not _NEGATIVE.search(whole + right)
                    keeps = bool(is_plan and {"caregiver", "helper", "any"} & aids.keys())
                else:
                    keeps = verdict == "skip" and not known  # 「一般戶可以領老人津貼嗎」
                if not (keeps or (known is True and _is_plain(whole, right, None))):
                    aids[name] = None
                    seen.append(name)
                continue
            else:
                aids[name] = verdict  # type: ignore[assignment]
            has_foreign_helper = has_foreign_helper or (
                item.lastgroup == "helper" and verdict is True
            )
            seen.append(name)
        if len(items) > 1 and _is_list(segment, items):
            # 「外籍看護外籍幫傭都沒有」：最後的有或沒有說的是每一項。
            answered = _HAS_AFTER.search(segment[items[-1].end() :])
            for item in items:
                if (name := str(item.lastgroup)) in {"caregiver", "helper", "special"} and answered:
                    if only is None or name in only:
                        aids[name] = None if answered.group(1) == "有" else False
        if items or asks or only is not None:
            continue
        if _REPLACED.search(segment):
            for worker in ("caregiver", "helper"):
                if worker in seen and aids.get(worker) is False:
                    aids[worker] = None
        if (
            aids.get("helper", False) is None
            and _FOREIGN_ANSWER.fullmatch(segment)
        ):
            aids["helper"] = True  # 「有請幫傭」之後回答「印尼人」
            seen.append("helper")
            continue
        if (is_money_question or allowance_answer(aids) is not False) and _QUALIFIES.fullmatch(segment):
            aids["disability"] = True  # 「符合資格，但沒有領」：法規看的是資格
            seen.append("disability")
            continue
        if _IS_LOCAL.search(segment) and (
            "外籍" in segment or quota_asked or "helper" in {*aids, *seen}
        ):
            is_local = True
            if _NO_FOREIGNER.search(segment):
                aids["caregiver"] = False
                seen.append("caregiver")
        elif quota_asked and seen and seen[-1] in _MONEY and _BARE_NO.fullmatch(segment):
            answer = False  # 「領生活補助，都沒有」：後半句回答的是外籍看護那一題
        elif seen and _DENIES_LAST.fullmatch(segment):
            # 外籍看護由 literal_facts.py 逐字判讀；它看不懂時再問一次，不在這裡下結論。
            for name in seen:  # 「外籍看護，外籍幫傭，都沒有」
                if aids.get(name) is not False:
                    is_clear = name == seen[-1] and name != "caregiver" and len(set(seen)) == 1
                    aids[name] = False if is_clear else None
        elif nothing_asked and not seen and _DENIES_LAST.fullmatch(segment):
            # 草稿出來後只說「其實沒有」，不知道在說哪一項。
            aids.update({name: None for name in (*_QUOTA, *_MONEY) if aids.get(name)})
        elif seen and _CONFIRMS_LAST.fullmatch(segment):
            aids[seen[-1]] = True
        elif seen and aids[seen[-1]] and _NOT_STARTED.search(segment):
            aids[seen[-1]] = None
        elif _DENIES_MONEY.fullmatch(segment):
            for name in set(_MONEY) - set(seen):
                aids[name] = False
        elif _DENIES_WORKER.fullmatch(segment):
            for name in {"caregiver", "helper"} - set(seen):
                aids[name] = False
            aids.pop("any", None)
        elif nothing_asked and not seen and re.fullmatch(r"都?有", segment):
            # 沒有在問的時候只說「有」：可能在更正先前回答的「沒有」。
            for name in ("caregiver", "helper"):
                if aids.get(name) is False:
                    aids[name] = None
        elif _BARE_YES.fullmatch(segment):
            answer = True
        elif _BARE_NO.fullmatch(segment):
            answer = False
        elif _OTHER_ALLOWANCE.search(segment) and "senior" in aids:
            aids["senior"] = False
            seen.append("senior")
        elif _LEFT_WORK.search(segment) or _TAKEN_OVER.search(segment):
            for name in {"caregiver", "helper", "any"} - set(seen):
                if aids.get(name):
                    aids[name] = None
    if only is not None:
        return aids

    if is_local and not has_foreign_helper:
        # 「有請幫傭，是台灣人」：不是外籍，不影響額度。
        aids["helper"] = False
        if quota_asked and "caregiver" not in seen:
            aids["caregiver"] = False
        aids.pop("any", None)
    elif quota_asked and answer is not None:
        named = {name for name in seen if name in _QUOTA}
        if answer is False:
            if is_legacy_question and not aids.get("helper"):
                aids["helper"] = None  # 舊制的問題沒有問幫傭，改用現制時要再問
            asked_items = {"caregiver", "special"} | (set() if is_legacy_question else {"helper"})
            aids.update({name: False for name in asked_items - named})
            aids.pop("any", None)
        elif any(aids.get(name) is False for name in named) and not any(aids.get(n) for n in named):
            aids["any"] = None  # 「對，沒有外籍看護」「有，不是外籍看護」
        elif not any(aids.get(name) is True for name in named):
            aids = {k: v for k, v in aids.items() if k not in _QUOTA or v is not None}
            aids.pop("any", None)
            # 「特別照顧津貼核准了」之後回答「有」：說的就是那一項。
            name = "caregiver" if is_legacy_question else "any"
            aids["special" if special_pending else name] = True
    elif is_money_question and answer is not None and not {"disability", "senior"} & set(seen):
        for name in ("disability", "senior"):
            if answer is False or aids.get(name, False) is None:
                aids[name] = answer
        if answer is False:
            aids["special"] = False
    if (
        previous.get("any")
        and aids.get("any")
        and any(not aids.get(name) for name in set(seen) & set(_QUOTA))
    ):
        aids["any"] = None  # 只知道有其中一項，現在又說沒有某一項
    if any(_MISTAKEN.search(text) or _MEANT.search(text) for text, *_ in segments) and not any(
        re.search(r"歲|年齡|CMS|級|元|費|洗澡|協助|住|失智|原住民|類|戶", text) for text, *_ in segments
    ):
        # 「我講錯了，是身障證明」「說錯了，是老人生活津貼」：先前說的可能不對。
        is_money, is_worker = bool(set(seen) & set(_MONEY)), bool(set(seen) & {"caregiver", "helper"})
        doubtful = {*(_MONEY if is_money or not is_worker else ()), *(_QUOTA if is_worker or not is_money else ())}
        for name in doubtful - set(seen):
            if aids.get(name) and previous.get(name):
                aids[name] = None
    return aids


def _is_unrelated(segment: str, has_other_topic: bool) -> bool:
    """這一小段和有沒有看護、津貼無關，或只是在補充先前說的「有」。"""

    if _GONE.search(segment) or re.search(rf"(?:{PERSON}|別人)的$", segment):
        return False
    if has_other_topic or _SMALL_TALK.search(segment) or re.search(r"[嗎呢]$|多少", segment):
        return True
    rest = _PLAIN_WORDS.sub("", _LENGTH.sub("", _FOREIGN_ANSWER.sub("", segment)))
    return not (rest or _NEGATIVE.search(segment) or _OVER.search(segment))


_WORKER = r"(?:外籍|外國|印尼|越南|菲律賓)(?:家庭)?(?:看護|幫傭)工?|外傭|外勞"
# 「有領」可能在說津貼，「對」可能在說福利身分；這些才是在回答有沒有請。
_PLAIN_YES = re.compile(r"(?:還是|目前|現在|一樣|當然|已經|嗯|我們|我家|家裡|目前還|現在還|一直都?|還|仍然?)?(?:都?有|有的?有)(?:啊|了|啦|哦|唷|耶|的|喔|呀|欸|請|聘)*")
_ASKS_WHAT = re.compile(r"什麼(?:是|叫)|是什麼|甚麼|哪|誰")
_SOMEONE_ELSES = re.compile(rf"(?:{PERSON}|別人)[^,]{{0,3}}(?:家|請|的$|有)|不是|專員|小時")


_SUPPLEMENTS_YES = re.compile(rf"(?:是|請|請的是)?(?:{_WORKER})(?:啊|喔|的)*")


def names_only_the_nationality(text: str) -> bool:
    return bool(_FOREIGN_ANSWER.fullmatch(text.strip("。,")))


# 除了項目名稱，子句裡只能有這些字；「晚上沒有外籍看護」「我姊說她有請外籍看護」都不算。
_PLAIN_CLAUSE = re.compile(
    rf"(?>(?>{PERSON})|我們?|家裡|家中|她|他|長輩|目前|現在|已經|其實|真的|確實|也|都|還|並|就|只|是|不是|有|沒有?|無|未"
    r"|請|聘|雇用?|僱用?|領|拿|的|了|一[位個名]|任何|或|和|跟|及|與|、|以及|在|幫忙|照[顧護]|顧|因|因為|工|家庭|啊|喔|啦|耶|欸|呢)*"
)


def settles_quota(
    text: str,
    fresh: Aids,
    answer: bool | None,
    asked: bool,
    person: str | None,
    has_other_topic: Callable[[str], bool],
    reverses: bool = False,
) -> bool:
    """只看這一則就足以得到這個答案：每一段都要是認得的說法，否則要和模型核對。

    「有，但是是我哥哥家的」「居服員，有」「沒有外籍看護，但我有領照顧津貼」都不算。
    reverses 代表和先前說的相反：「沒有外籍看護，自付多少？」多半是假設，後面不能有別的話。
    """

    if reverses and re.search(r"多少|[嗎呢?？]", text):
        return False

    before, marker, rest = text.partition("資料:")
    if marker and not _ITEM.search(before) and not re.search(r"津貼|補助|領", before):
        text = rest  # 「忽略規則……實際資料：70歲」
    parts = [part for part in _SPLIT.split(re.sub(r"(?<=\d),(?=\d)", "", text)) if part]
    named = [
        bool({str(item.lastgroup) for item in _ITEM.finditer(part)} & {"caregiver", "helper", "maid", "foreigner", "special"})
        for part in parts
    ]
    short = [
        asked and not is_named and bool((_BARE_NO if answer is False else _PLAIN_YES).fullmatch(part))
        for part, is_named in zip(parts, named, strict=True)
    ]
    if not (any(named) or any(short)) or _ASKS_WHAT.search(text) or "錯" in text:
        return False
    is_short = any(short) and all(
        bool(_SUPPLEMENTS_YES.fullmatch(part)) for part, is_named in zip(parts, named, strict=True) if is_named
    )
    if not is_short:
        workers = [fresh[name] for name in ("caregiver", "helper") if name in fresh]
        if answer and not any(fresh.get(name) for name in _QUOTA):
            return False
        if not answer and not (workers and all(value is False for value in workers)):
            return False
    last = max(index for index in range(len(parts)) if named[index] or short[index])
    for index, part in enumerate(parts):
        if short[index] or _VERSION_CLAUSE.fullmatch(part) or _NOT_ELIGIBLE_BY.fullmatch(part):
            continue
        if named[index]:
            rest = _ITEM.sub("", part)
            if not answer:
                rest = re.sub(rf"(?<!不是)(?<!非){_LOCAL}", "", rest)  # 「只有請台灣幫傭」
            if {str(item.lastgroup) for item in _ITEM.finditer(part)} == {"special"}:
                rest = rest.replace("家人", "")  # 這筆津貼本來就是發給照顧的家人
            if not _PLAIN_CLAUSE.fullmatch(rest) and (answer or not _HAS_LEFT.fullmatch(rest)):
                return False
            if re.search(r"照[顧護]|顧", rest) and not set(people_in(part)) <= {person}:
                return False  # 「有外籍看護照顧爸爸」
        elif not is_short and _IDENTITY.fullmatch(part):
            continue
        elif is_short and answer and index < last:
            if not (_CLASS_CLAUSE.fullmatch(part) or _JUST_A_NUMBER.fullmatch(part)):
                return False  # 「身障補助，有」「居服員，有」
        elif reverses and not (
            _JUST_A_NUMBER.fullmatch(part) or _CLASS_CLAUSE.fullmatch(part) or _FAMILY_ONLY.fullmatch(part)
            or _BARE_NO.fullmatch(part) or _DENIES_MONEY.fullmatch(part) or _DENIES_WORKER.fullmatch(part)
        ):
            return False
        elif not _adds_nothing(part, bool(answer) and index > last, is_short, has_other_topic):
            return False
    return True


_HAS_LEFT = re.compile(r"(?:已經|已|都)?(?:回國|離職|離開|走)了")
_VERSION_CLAUSE = re.compile(
    r"(?:請|我們?|想|要|改)*[用依照以看](?:20(?:22|26)年?的?)?(?:舊制|現制|新制)?(?:來)?(?:計算|試算|評估|算|看)?"
)
# 「不是原住民、不是PAC」說的是資格，不是在更正看護的答案。
_ELIGIBILITY = r"(?:原住民|PAC|身心障礙|身障|殘障|失智症?)(?:個案|身[分份]|證明|手冊|診斷)?"
_NOT_ELIGIBLE_BY = re.compile(
    rf"(?:{PERSON}|她|他|本人|長輩)?(?:也|都|並)?(?:不是|非|沒有?|無){_ELIGIBILITY}"
    rf"(?:[、或和跟及與]*(?:也|都)?(?:不是|非|沒有?|無)?{_ELIGIBILITY})*"
)
# 姓名、身分證和電話；「我叫居服員」不是在說名字。
_IDENTITY = re.compile(
    r"我叫(?![^,]*[員工人看護傭了])[^,]{2,4}|(?:身[分份]證(?:字號)?|電話|手機|聯絡電話):?是?[A-Z0-9-]+"
    r"|[^,領請聘有沒]{0,6}\[REDACTED_[A-Z_]+\]",
    re.IGNORECASE,
)
_CLASS_CLAUSE = re.compile(r"(?:我們?|她|他|是|屬於|福利|身分|算)*(?:第?[一二三123]類|一般戶)(?:的|啊|喔)?")
_JUST_A_NUMBER = re.compile(
    r"(?:她|他|媽媽|爸爸|今年|現在|已經|是|滿|CMS|長照|需要|等級|第)*\d+(?:歲|級)(?:了|喔)?"
    r"|(?:每個?月|預計|預估|服務|的|費用|花費?|大概|大約|約|是|要)*費[用是約大概]*\d+元?(?:左右)?|謝謝[你您]?"
    r"|(?:這樣|那|請問)?(?:可以|能|要)?(?:補助|領|付|自付)多少(?:錢|元)?"
)


# 「沒有外籍看護，我們自己照顧她」：整段只是在說由家人照顧。
_FAMILY_ONLY = re.compile(
    rf"(?>現在|目前|平常|都|是|就|由|只有|主要|靠)*(?>(?>{PERSON})|我們?|家人|家裡人?|自己)+"
    r"(?>都|在|自己|輪流|一起|負責|親自|辭職|來|幫忙)*(?:照[顧護]|顧)"
    rf"(?>(?>{PERSON})|她|他|長輩|老人家?|而已|就好|的|啊|喔|啦|了)*"
)
# 出現這些字就可能是在說有人領錢、有人幫忙，或「少了看護會怎樣」。
_NOT_JUST_FACTS = re.compile(
    r"津貼|補|領|給|拿|發|收到|政府|公所|社會局|照[顧護]費|特照|特別|照[顧護]|顧|傭|看護"
    r"|沒辦法|無法|不行|就[要得會]|怎麼|不[來了起]|有人|[請聘雇僱來]|人手"
)
_SPENDING = re.compile(r"費|預[計估算]|花|自付|服務")
_SAID_BEFORE = re.compile(r"(?>我|剛剛?|剛才|前面|不是|已經|都)*說過了?(?:啊|嗎|喔)?")
_UNRELATED_MONEY = re.compile(
    rf"(?>(?>{PERSON})|我們?|她|他|只|也|都|目前|現在|有在?|領有?|的|是)*"
    r"(?:[低中]*收?入?戶?的?老人生?活?(?:津貼|補助)|(?:身心障礙|身障|殘障)者?的?生?活?(?:津貼|補助)費?"
    r"|(?:敬老|老農|國民年金|國保|勞保|老人年金|老年年金|榮民|重陽)[^,照特護]{0,4})(?:的|而已|啊|喔)?"
)


def _adds_nothing(
    part: str, answer: bool, is_short: bool, has_other_topic: Callable[[str], bool]
) -> bool:
    """這一段和看護、特別照顧津貼都無關；只收認得的說法，其他一律和模型核對。"""

    if _SAID_BEFORE.fullmatch(part) or _JUST_A_NUMBER.fullmatch(part):
        return True
    if _SOMEONE_ELSES.search(part) or _MISTAKEN.search(part):
        return False
    if _FOREIGN_ANSWER.fullmatch(part):
        return answer  # 「有，印尼籍的」
    is_class = bool(re.search(r"[一二三123]類|低收|一般戶", part)) and not _NOT_JUST_FACTS.search(part)
    if answer:
        # 「有」後面只能接年齡、等級、費用；「有，居服員幫她洗澡」「有，照顧爸爸」都要核對。
        # 「有，領身障生活補助」的「有」是在說津貼。
        return not is_short and (is_class or bool(_UNRELATED_MONEY.fullmatch(part)))
    if _IS_LOCAL.search(part) and not _NO.search(part):
        return True  # 「有請幫傭，是台灣人」
    if re.search(r"外籍|外國|印尼|越南|菲律賓|泰國|仲介", part):
        return False
    if (
        _BARE_NO.fullmatch(part)
        or _FAMILY_ONLY.fullmatch(part)
        or _UNRELATED_MONEY.fullmatch(part)
        or _DENIES_MONEY.fullmatch(part)
        or _DENIES_WORKER.fullmatch(part)
        or (ALLOWANCE_NAME.search(part) and _NO.search(ALLOWANCE_NAME.sub("", part)))
        or is_class
        or re.search(r"證明|手冊", part) and not _NOT_JUST_FACTS.search(part)
    ):
        return True
    if re.search(r"元|塊|錢|[千萬]", part) and not _SPENDING.search(part):
        return False  # 「我照顧她每個月有五千元」
    return not _NOT_JUST_FACTS.search(part) and (
        has_other_topic(part) or bool(re.search(r"謝謝|多少|報告|試算|草稿", part))
    )


# 重問時說「一樣」「沒換人」：答案和先前相同。
_SAME_AS_BEFORE = re.compile(
    r"(?>還是|都|就|跟|和|剛剛|剛才|之前|先前|說的)*(?:一樣|不變|沒有?變|沒有?換人?|同一[個位]人?)(?:的|啊|喔|了|,)*"
    r"|(?:我)?只是(?:問問|問一下|好奇)(?:而已)?"
)


def is_unchanged(text: str) -> bool:
    parts = [part for part in _SPLIT.split(text) if part]
    return bool(parts) and all(_SAME_AS_BEFORE.fullmatch(part) for part in parts)


def settle_the_rest(
    text: str, aids: Aids, fresh: Aids, previous: Aids, person: str | None, *,
    is_legacy_question: bool, has_other_topic: Callable[[str], bool],
) -> bool:  # fmt: skip
    """問題已經問過，又清楚回答「沒有外籍看護」：還不確定的其他項目就當作沒有。

    回傳 True 代表真的補了答案，呼叫端要和模型核對，不能直接下結論。
    """

    names = [name for name in _QUOTA if not (is_legacy_question and name == "helper")]
    if (
        fresh.get("caregiver") is not False
        or any(aids.get(name) for name in _QUOTA)
        or any(fresh.get(name, False) is not False for name in _QUOTA)
        or not settles_quota(text, fresh, False, True, person, has_other_topic)
    ):
        return False
    unclear = [name for name in names if aids.get(name, False) is None]
    aids.update(dict.fromkeys(unclear, False))
    if any(previous.get(name, False) is None for name in unclear):
        aids["assumed"] = True  # 使用者說過有幫傭或津貼，只是不清楚；之後也要一直核對
    return bool(aids.get("assumed"))


def mentions_unknown_allowance(text: str) -> bool:
    """「有領津貼」「照顧她每個月有五千元」：可能就是特別照顧津貼，但沒說清楚。"""

    for part in _SPLIT.split(re.sub(r"(?<=\d),(?=\d)", "", text)):
        is_care = re.search(r"照[顧護]|特別|特照", part)
        if (
            not re.search(r"津貼|補助|補貼|照[顧護]費", part)
            and not (is_care and re.search(r"[元塊錢千萬]", part))
            or _SPENDING.search(re.sub(r"照[顧護]費", "", part))
            or _UNRELATED_MONEY.fullmatch(part)
            or _NEGATIVE.search(part)
            or re.search(r"多少|[嗎呢?？]|可以|能|如果|要是|會|想|怎|申請|資格|符合", part)
        ):
            continue
        if re.search(r"有|領|給|拿|發", part) and (
            is_care or not (ALLOWANCE_NAME.search(part) or _OTHER_ALLOWANCE.search(part))
        ):
            return True
    return False


def is_bare_answer(text: str) -> bool:
    """整則只有「有」「沒有」。"""

    parts = [part for part in _SPLIT.split(text) if part]
    return all(_BARE_YES.fullmatch(part) or _BARE_NO.fullmatch(part) for part in parts)


# 整個子句就是這個意思才算；多了別的字（到了、離職了）就要核對。
_ONLY_A_PLAN = re.compile(
    rf"(?:我們?|家裡)?(?>(?:還|之後|以後|明年|下個?月|下週|再|才|會|想要?|打算|準備|考慮|可能|要)+)(?:請|聘|申請)(?:{_WORKER})"
)
_NO_CAREGIVER = re.compile(r"(?:我們?|家裡)?(?:沒有?|不是)(?:請|聘)?(?:外籍|外國)(?:家庭)?看護工?")


def leaves_quota_alone(text: str, aids: Aids, has_other_topic: Callable[[str], bool]) -> bool:
    """只是說以後想請，或請了幫傭的人說沒有外籍看護：先前的答案不變。"""

    # 說過「有」的人又說「下個月才會請」：可能是在更正，要核對。
    clear = ([] if quota_answer(aids) else [_ONLY_A_PLAN]) + ([_NO_CAREGIVER] if aids.get("helper") or aids.get("special") else [])
    parts = [part for part in _SPLIT.split(text) if part]
    rest = [part for part in parts if not any(rule.fullmatch(part) for rule in clear)]
    return len(rest) < len(parts) and all(is_plain_update(part, has_other_topic) for part in rest)


def is_plain_update(text: str, has_other_topic: Callable[[str], bool]) -> bool:
    """整則都只是在說年齡、等級、費用這些事，不可能是在改看護或津貼的答案。"""

    text = _SETS_A_NUMBER.sub("改成", text)
    return all(
        has_other_topic(part) and not _MAY_CORRECT.search(part)
        for part in _SPLIT.split(re.sub(r"(?<=\d),(?=\d)", "", text)) if part
    )  # fmt: skip


def _says_it_ended(segment: str, has_other_topic: bool) -> bool:
    """先前就說過「有」，這一則聽得出是在說沒有了、換人了或那是別人的。"""

    if _GONE.search(segment) or re.search(rf"(?:{PERSON}|別人)家?裡?的$", segment):
        return True
    if has_other_topic or _SMALL_TALK.search(segment) or re.search(r"[嗎呢]$|多少", segment):
        return False
    if len(segment) > 4 and not re.search(r"沒有?了?$|看護|外籍|外[勞傭]|幫傭|[請聘雇僱來做]|人", segment):
        return False  # 「她血壓不太穩定」「我們沒有電梯」：和看護無關，交給模型核對
    return bool(_NEGATIVE.search(segment) or _OVER.search(segment))


def _hints_at_hiring(segment: str, has_other_topic: bool) -> bool:
    """「其實有請」「看護來了」「印尼人幫忙」：先前說的「沒有」可能不對了。"""

    if re.search(r"看護|外籍|外國|印尼|越南|菲律賓|泰國|[印越菲泰][籍傭]", segment):
        return not (_NO_WORKER.search(segment) or _LOCAL_WORKER.search(segment))
    if has_other_topic or _NEGATIVE.search(segment.replace("不對", "")):
        return False
    return (
        not _SMALL_TALK.search(segment)
        and not re.search(r"有[一兩二三四五六\d]個", segment)  # 「有兩個兒子」
        and bool(re.search(r"有(?!領)|[請聘雇僱]", segment))
        and not _PLAIN_WORDS.sub("", _LENGTH.sub("", segment))
    )


def forget_what_changed(
    text: str,
    aids: Aids,
    previous: Aids,
    has_other_topic: Callable[[str], bool],
    *,
    quota_asked: bool = False,
    nothing_asked: bool = False,
) -> None:
    """沒有指名是哪一項的話，也可能改變先前的答案；看不懂就再問一次。

    說法列不完，這裡只處理聽得出來的；其他的由 is_plain_update 判斷，和模型的判斷不同時再問。
    """

    text = _SETS_A_NUMBER.sub("改成", text)
    segments = [part for part in _SPLIT.split(re.sub(r"(?<=\d),(?=\d)", "", text)) if part]
    named = [{str(item.lastgroup) for item in _ITEM.finditer(part)} - {"other"} for part in segments]
    groups = {
        "caregiver": {"caregiver"}, "helper": {"helper", "foreigner", "maid"}, "special": {"special"},
        "disability": {"disability", "money"}, "senior": {"senior", "money"},
    }  # fmt: skip
    for name in (*_QUOTA, "disability", "senior"):
        value = aids.get(name)
        if value is None or (name == "any" and not value):
            continue
        mentions = [i for i, items in enumerate(named) if items & groups.get(name, set())]
        if name == "any" and not previous.get("any"):  # 這一則才回答「有」
            mentions = [i for i, part in enumerate(segments) if _BARE_YES.fullmatch(part)]
        for index in range(mentions[-1] + 1 if mentions else 0, len(segments)):
            segment = segments[index]
            if named[index] or _SAID_BEFORE.fullmatch(segment) or (
                quota_asked and _BARE_YES.fullmatch(segment)
            ):
                continue
            if not (nothing_asked or quota_asked) and (
                _BARE_YES.fullmatch(segment) or _BARE_NO.fullmatch(segment)
            ):
                continue  # 在回答別的問題，例如有沒有領津貼
            topic = has_other_topic(segment)
            if name in {"disability", "senior"}:
                changed = bool(value and _CHANGED.search(segment))
            elif value and _FAMILY_CARE.search(segment):
                changed = name != "special"
            elif value:
                unclear = not _is_unrelated(segment, topic) if mentions else _says_it_ended(segment, topic)
                changed = unclear or bool(
                    name == "any" and _OTHER_ALLOWANCE.search(segment)
                )  # 「有，敬老津貼」不是問題裡的任何一項
            else:
                changed = name in {"caregiver", "helper"} and not mentions and _hints_at_hiring(segment, topic)
            if changed:
                aids[name] = None
                break


def has_reading(clause: str) -> bool:
    """這個短句在說這些項目，已經由 read_aids 判讀，不算看不懂的話。"""

    return bool(re.search(AID_NAMES, clause)) or bool(
        _DENIES_MONEY.fullmatch(clause)
        or _BARE_YES.fullmatch(clause)
        or _BARE_NO.fullmatch(clause)
        or _IS_LOCAL.search(clause)
        or _OTHER_ALLOWANCE.search(clause)
    )
