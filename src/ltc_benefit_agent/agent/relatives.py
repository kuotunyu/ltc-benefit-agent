"""分辨使用者的話在說哪一位家人。

一份報告只能放一個人的資料，放錯人比多問一句嚴重得多：

- 明說要換人（「換我婆婆」「我爸爸也想申請」）：從這則訊息重新開始。
- 說的是照顧者、去問了誰、同住的人：不影響正在評估的那一位。
- 分不出來：交給呼叫端先問清楚，問到之前不採用那幾句。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field


Sentence = tuple[list[str], bool]  # （短句, 是不是疑問句）

_ALIASES = {
    alias: name
    for name, aliases in {
        "你自己": "你自己 我自己 我本人",
        "爸爸": "爸爸 老爸 阿爸 父親 爸",
        "媽媽": "媽媽 老媽 阿母 老母 母親 媽",
        "公公": "公公",
        "婆婆": "婆婆",
        "岳父": "岳父 丈人",
        "岳母": "岳母 丈母娘",
        "阿公": "阿公 爺爺 祖父",
        "外公": "外公",
        "阿嬤": "阿嬤 阿媽 奶奶 祖母",
        "外婆": "外婆",
        "先生": "先生 丈夫 老公",
        "太太": "太太 妻子 老婆",
        "老伴": "老伴",
        "哥哥": "哥哥 大哥 二哥 哥",
        "姊姊": "姊姊 姐姐 大姊 大姐 姊 姐",
        "弟弟": "弟弟 弟",
        "妹妹": "妹妹 妹",
        "兒子": "兒子",
        "女兒": "女兒",
        "媳婦": "媳婦",
        "女婿": "女婿",
        "孫子": "孫子",
        "孫女": "孫女",
        "叔叔": "叔叔 叔",
        "伯伯": "伯伯 伯父 伯",
        "姑姑": "姑姑 姑媽 姑",
        "阿姨": "阿姨 姨媽 姨",
        "舅舅": "舅舅 舅",
        "鄰居": "鄰居",
        "朋友": "朋友",
        "親戚": "親戚",
        "嬸嬸": "嬸嬸 嬸",
        "嫂嫂": "大嫂 二嫂 嫂嫂 嫂子 嫂",
        "姊夫": "姊夫 姐夫",
        "妹夫": "妹夫",
        "弟媳": "弟媳 弟妹",
        "伯母": "伯母",
        "姑丈": "姑丈",
        "姨丈": "姨丈",
        "舅媽": "舅媽",
        "繼父": "繼父 後爸",
        "繼母": "繼母 後母 後媽",
        "養父": "養父 乾爸",
        "養母": "養母 乾媽",
        "伴侶": "伴侶 男友 女友 男朋友 女朋友 未婚夫 未婚妻",
        "孩子": "孩子 小孩",
        "姪子": "姪子 侄子 姪女 侄女 外甥女 外甥",
        "同事": "同事",
        "室友": "室友",
    }.items()
    for alias in aliases.split()
}
SELF = "你自己"
PERSON = "|".join(sorted(_ALIASES, key=len, reverse=True))
_NAMED = re.compile(PERSON)
_MY = r"(?:我們|我)?(?:家)?的?"

# 「跟先生住」說的是同住的人。
COMPANION = re.compile(
    rf"[和跟與同陪](?:我|她|他|著)?的?(?:{PERSON}|家人|[、和跟與]){{1,5}}(?:一起|同)?住"
)
# 「姊姊說她 82 歲」「我再問一下哥哥」：只是消息來源。
_SOURCE = re.compile(
    rf"{_MY}(?:{PERSON})(?:有|剛|昨天|今天|也|都|就)*(?:[跟和]我們?)?"
    r"(?:說|講|告訴我們?|表示|覺得|認為|記得)(?!錯)(?:過|了|是)?"
)
_ASKING_SOMEONE = re.compile(
    r"(?:我們?|再|先|有|去|剛|已經|要|會|想|改天|等|回去|打電話|打去|下次|可能|得|需要)*"
    rf"(?:問|請教|聯絡|找)(?:了|過|一下|到|看看|問|清楚)*{_MY}(?:{PERSON})"
    r"(?:看看|一下|確認|再說|再回覆?|討論|商量|清楚|才知道|吧|喔|好了)*"
)
# 「那是我婆婆的 CMS」是在說先前那個值不屬於這位家人。
_BELONGS_TO_OTHER = re.compile(rf"(?:是|屬於){_MY}(?:{PERSON})的")

_CARE = r"(?:照顧|照護|顧)"
# 「需要人照顧」「沒辦法照顧自己」說的是被照顧的人，不是照顧者。
_BEING_CARED_FOR = re.compile(
    rf"(?:需要?|必須|受|要)(?:長期|全天|24小時|有?人|他人|別人|家人|專人)*(?:來|幫忙|在)*{_CARE}"
    rf"(?!他|她|我|{PERSON})"
    rf"|(?:沒有?|有|靠|找|請|由|給|讓|被)(?:他人|別人|人|家人|專人|[^,]{0,6}(?:看護工?|幫傭)|外看|外傭|[菲印泰越]傭|居服員|機構)"
    rf"(?:可以|能|來|幫忙|在|的)*{_CARE}(?:他|她)?"
    r"|(?:自我|(?<!我)自己)照[顧護]|照[顧護]自己|顧不了自己"
    r"|照[顧護](?:及|管理|服務|專員|中心|組合|計畫|需要|需求|機構|之家|個案)"
    r"|(?:長期|日間|急性後期|後期|整合|居家)照[顧護]|[回照兼不]顧(?=[問慮客名及])|顧[問慮客名及]"
)
_CARING = re.compile(rf"{_CARE}")
_CARED_PERSON = re.compile(rf"{_CARE}{_MY}({PERSON})")
_CAREGIVER_IS = re.compile(rf"{_CARE}(?:他|她|{PERSON})?(?:的人|者|的)?(?:是|為|:){_MY}({PERSON})")
# 「媽媽 62 歲了，沒辦法照顧他」：照顧的是前面提到的那一位。
_CANNOT_CARE = re.compile(
    rf"(?:沒(?:辦法|力氣|體力|空|時間)|無法|不能|很難|照?顧不)[^,]{{0,4}}(?:{_CARE}|來|了|動)"
)
# 順口提到的近況，和評估無關。
_ELSEWHERE = re.compile(
    rf"({PERSON})(?![^,]{{0,6}}(?:需要|要人|有人))[^,]{{0,8}}"
    r"(?:退休|上班|工作|付錢?|出錢|過世|往生|去世|不在了|走了|國外|外地|嫁|接送|陪|幫忙|很忙|沒空)"
)

_NOT_A_SWITCH = r"(?![^,]{0,8}(?:照顧|照護|顧|付|出錢|接手|接送|帶|陪|住|負責|處理|幫忙))"
_ASK_ABOUT = r"(?:幫|替|算|看|問|評估|試算|查|申請)"
# 明說要換一位。
_SWITCH = re.compile(
    rf"[換改](?:成|到|{_ASK_ABOUT}|一下|來)*{_MY}({PERSON}){_NOT_A_SWITCH}"
    rf"|(?:接下來|接著|再來|下一[位個])(?:是|換|輪到|要|想|再|{_ASK_ABOUT}|一下)*{_MY}({PERSON})"
    rf"{_NOT_A_SWITCH}"
)
# 已經在評估別人時，這些說法才代表換人；第一次提到時只是在說要評估誰。
_SWITCH_FROM_SOMEONE = re.compile(
    rf"(?:再|也|順便|另外|還有|還要|現在|那|想)(?:也|再|要|想|請|麻煩|來)*"
    rf"(?:幫|替|算|看|評估|試算|查)(?:{_ASK_ABOUT}|一下)*{_MY}({PERSON}){_NOT_A_SWITCH}"
    rf"|({PERSON})[^,]{{0,4}}(?:也|要|想)+[^,有過]{{0,4}}(?:申請|試算|評估|問|算)"
    rf"|({PERSON})(?:呢$|那邊|那份|的(?:部分|情況|補助|資格|$))"
    rf"|那(?:我|麼)*({PERSON})\w{{0,2}}呢"
    rf"|(?:回到|回來|回頭|繼續|改回|換回)(?:看|算|問|講|說|到|評估)*{_MY}({PERSON})"
)
# 「這次是要幫媽媽申請」：第一則就提到好幾位時，看是要替誰申請。
_ON_BEHALF_OF = re.compile(rf"(?:幫|替|為){_MY}({PERSON})[^,]{{0,4}}(?:申請|問|評估|試算|查|看|算)")
_ANOTHER_PERSON = re.compile(
    r"另[一外]?位|另[一外]?個(?=家人|長輩|人|$)|(?<!沒)(?<!沒有)(?<!不)(?<!不用)(?<!有要)換(?:人(?!工)|[一1][位個])|(?:別|其他)的?(?:家人|長輩|人)的"
)
# 「還是先看媽媽的報告好了」「我要問的是媽媽」：整句只說要看誰。
# 「另一位專員」「外籍看護換人」說的不是要評估的人。
_STAFF = re.compile(r"照顧者|看護|幫傭|外傭|[菲印泰越]傭|專員|照專|醫[師生]|護理|居服員|社工|個管|督導|窗口")
# 「女兒幫我填的」：女兒只是幫忙。
_HELPER = re.compile(rf"({PERSON})(?:在|來|會|都|有)?(?:幫|替|陪|教|帶)我(?!們?(?:{PERSON}))")
# 「哥哥幫我查到 CMS 是 4 級」：拿掉幫忙的部分，後面說的還是個案。
_HELPED = re.compile(
    rf"{_MY}(?:{PERSON})(?:在|來|會|都|有)?(?:幫|替|陪|教|帶)我(?!們?(?:{PERSON}))們?"
    r"(?:去|打電話)?(?:查|問|看|填|寫|申請|辦|確認)?(?:到|過|好|了|的)*"
    r"(?:區公所|公所|照管中心|1966|醫院|衛生所)?(?:說|講)?(?:是(?!否))?"
)
_ABOUT = re.compile(
    r"(?:剛|剛才|我們?|要|想|請|先|還是|那|是|說|講|幫|替|問|看|算|評估|的|今天|只|再|改|一下|其實|應該|麻煩|好|回到|回來|不過|但|這次)*"
    rf"({PERSON})(?:的|那份|那位|報告|部分|情況|資格|補助|就|先|給我|來|好|了|吧|喔|啦|可以|能|領|申請|多少|什麼|嗎|呢|結果|開始|看|算|問|查|試|評估)*"
)
_ALSO = re.compile(r"也|另外|還有|還要|順便|再|換|呢$")
# 「我今年 66 歲」「我 CMS 2 級」：使用者在說自己。
_ABOUT_SELF = re.compile(
    r"^本人(?!不)"
    r"|^我(?=(?:今年|現在|已經|也|都|的|快|才|是)*(?:CMS[^,]{0,3}[2-8]級|[\d一二三四五六七八九十]+歲"
    r"|洗澡|穿衣|走路|吃飯|如廁|上廁所))"
    r"|^我(?=(?:也|還)(?:想|要|需要)(?:申請|評估|試算)(?:長照|補助|$))"
)

_AGE = re.compile(r"\d歲|[一二三四五六七八九十]歲")


@dataclass(slots=True)
class Attribution:
    """一則訊息依人物拆開的結果。"""

    person: str | None
    # 說的是正在評估的人，可以逐字判讀。
    sentences: list[Sentence] = field(default_factory=list)
    # 夾雜照顧者的句子：不逐字採用，只當作模型填值的根據。
    hints: list[Sentence] = field(default_factory=list)
    switched: bool = False
    # 分不出是不是要換成這些人；about_other 是在說第一位的句子。
    others: tuple[str, ...] = ()
    about_other: list[Sentence] = field(default_factory=list)


def people_in(text: str) -> list[str]:
    """依出現順序列出提到的家人，不含同住的人和消息來源。"""

    text = _SOURCE.sub("", COMPANION.sub("", text))
    return list(dict.fromkeys(_ALIASES[alias] for alias in _NAMED.findall(text)))


def _about_self(clause: str, current: str | None) -> str:
    if current is not None and clause.startswith("本人"):
        return clause  # 填表時的「本人」是正在評估的那一位
    return _ABOUT_SELF.sub("我自己", clause)


def _says_switch(clause: str) -> bool:
    return any(
        pattern.search(clause)
        for pattern in (_SWITCH, _SWITCH_FROM_SOMEONE, _ANOTHER_PERSON)
    )


def _switch_target(
    clauses: list[str], current: str | None, *, has_case: bool, seen: frozenset[str]
) -> tuple[bool, str | None, str | None]:
    """（有沒有明說換人, 換成誰, 可能要換成誰）。

    has_case 代表已經有資料，但沒說過是誰；seen 是先前評估過的人。
    """

    found: str | None = None
    maybe: str | None = None
    for clause in clauses:
        match = _SWITCH.search(clause)
        if match is None and (
            current is not None or (has_case and _ALSO.search(clause))
        ):
            match = _SWITCH_FROM_SOMEONE.search(clause)
            if match is not None and SELF in people_in(clause) and "呢" not in clause:
                maybe = SELF  # 「我也想申請」可能是替家人申請
                continue
            if match is not None and "影響" in clause:
                maybe = _ALIASES[next(filter(None, match.groups()))]
                continue
        is_mention = match is None and current is not None
        if is_mention:
            match = _ABOUT.fullmatch(clause)
        if match is not None:
            name = _ALIASES[next(filter(None, match.groups()))]
            if is_mention and name not in {current, *seen}:
                maybe = name  # 「女兒可以領補助嗎」：沒評估過的人先問一聲
                continue
            found = name
            if found != current:
                return True, found, None
    if found is not None:
        return False, found, None
    if any(
        _ANOTHER_PERSON.search(clause)
        and not _STAFF.search(clause)
        and not re.search(r"住|換人(?:來|去|幫|申請|送)", clause)
        for clause in clauses
    ):
        names = [name for clause in clauses for name in people_in(clause)]
        return True, next((name for name in names if name != current), None), None
    return False, None, maybe


def is_only_naming(clause: str) -> bool:
    """「不過今天只問媽媽」：只說要看誰，沒有帶任何資料。"""

    return bool(_ABOUT.fullmatch(clause))


def _caregivers(clauses: list[str]) -> set[str] | None:
    """這句話提到的照顧者；空集合代表照顧者是使用者自己，None 代表沒在講照顧者。"""

    found: set[str] = set()
    is_caring = False
    previous: list[str] = []
    for clause in clauses:
        active = _BEING_CARED_FOR.sub("", clause)
        names = people_in(clause)
        if _CARING.search(active):
            is_caring = True
            named = _CAREGIVER_IS.search(active)
            if named is not None:
                found.add(_ALIASES[named.group(1)])
            else:
                cared = {_ALIASES[alias] for alias in _CARED_PERSON.findall(active)}
                found |= set(names) - cared
                if not set(names) - cared and "我" not in clause and _CANNOT_CARE.search(active):
                    found |= set(previous[-1:])
        previous = names or previous
    return found if is_caring else None


def attribute(
    sentences: list[Sentence],
    current: str | None,
    topics_of: Callable[[str], set[str]],
    *,
    deciding: frozenset[str],
    ignorable: frozenset[str],
    has_case: bool = False,
    seen: frozenset[str] = frozenset(),
    prefer: str | None = None,
) -> Attribution:
    """把每個短句歸到正在評估的人、別人，或旁人。

    topics_of 回傳短句談到的欄位；deciding 是「說了這些，多半就是在描述要評估的人」，
    ignorable 是「順口提到別人時也常出現」的欄位。
    """

    cleaned: list[Sentence] = []
    for clauses, is_question in sentences:
        kept = [
            _about_self(
                _BELONGS_TO_OTHER.sub("不是", _SOURCE.sub("", _HELPED.sub("", clause))),
                current,
            )
            for clause in clauses
            if not (_ASKING_SOMEONE.fullmatch(clause) and not _SWITCH.search(clause))
        ]
        kept = [clause for clause in kept if clause]
        if kept:
            cleaned.append((kept, is_question))

    every_clause = [clause for clauses, _ in cleaned for clause in clauses]
    mentioned = list(dict.fromkeys(name for c in every_clause for name in people_in(c)))
    care = [_caregivers(clauses) for clauses, _ in cleaned]
    bystanders = set().union(*(names for names in care if names))
    if current is not None or len(mentioned) > 1:
        bystanders |= {
            _ALIASES[match.group(1)]
            for match in map(_ELSEWHERE.search, every_clause)
            if match is not None
        }
    bystanders |= {_ALIASES[a] for c in every_clause for a in _HELPER.findall(c)}
    if any(names is not None and not names for names in care):
        bystanders.add(SELF)  # 沒說是誰在照顧，就是使用者自己
    if current is None and not has_case and set(mentioned) - bystanders - {SELF}:
        about_self = set().union(
            *(topics_of(clause) for clause in every_clause if SELF in people_in(clause))
        )
        if not about_self & (deciding - {"age"}):
            bystanders.add(SELF)  # 「我今年 52 歲，跟她住」說的是使用者自己
    bystanders -= {current, prefer}

    switched, target, maybe = _switch_target(
        every_clause, current, has_case=has_case, seen=seen
    )
    if target is not None and target in bystanders:
        switched, target = False, None
    # 「不過今天只問媽媽」：說清楚了要看誰，提到別人就只是順帶一提。
    stays = target is not None and target == current

    # 每個短句在說誰；沒有指名的，沿用前一個短句說的人（None 是正在評估的人）。
    owned: list[list[tuple[str, str | None]]] = []
    topics: dict[str | None, set[str]] = {}
    owner: str | None = None
    after_caregiver = False
    is_aside = False
    for (clauses, _), caregivers in zip(cleaned, care, strict=True):
        after_caregiver = after_caregiver or caregivers is not None
        line: list[tuple[str, str | None]] = []
        for clause in clauses:
            everyone = people_in(clause)
            names = [name for name in everyone if name not in bystanders]
            if everyone and not names:
                owner = None
                is_aside = caregivers is None
                continue  # 只提到旁人的短句
            is_aside = is_aside and not names
            if is_aside and re.match("[他她]", clause):
                continue  # 「姊姊付一半，她是低收入戶」說的還是姊姊
            if not names and after_caregiver and _AGE.search(clause):
                continue  # 「弟弟在照顧，他 45 歲」分不清是誰的年齡
            if prefer is not None and not names and re.match("[他她]", clause):
                continue  # 提到兩位之後的「他」，不知道在說誰
            owner = names[0] if names else owner
            if switched and not topics_of(clause) and _says_switch(clause):
                continue  # 「換我婆婆」沒有別的內容
            for name in names or [owner]:
                topics.setdefault(name, set()).update(topics_of(clause))
            line.append((clause, owner))
        owned.append(line)

    others: list[str] = []
    if switched:
        person = target
    elif current is None:
        named = [name for name in topics if name is not None]
        described = [name for name in named if topics[name] - ignorable] or named
        chosen = [_ALIASES[a] for c in every_clause for a in _ON_BEHALF_OF.findall(c)]
        if len(set(chosen)) == 1:
            described = chosen[:1]
        elif len(described) == 1 and len(named) > 1:
            # 「媳婦是原住民，婆婆不是」：另一位也有內容，不能只挑一位。
            described += [
                name
                for line in owned
                for clause, who in line
                if who not in {None, described[0]} and re.search("[是有沒不]", clause)
                for name in [who]
            ]
        if prefer in described:
            described = [prefer]
        person = described[0] if len(described) == 1 else None
        if len(described) > 1 and any(topics[name] for name in described):
            return Attribution(person=None, others=tuple(described))
    else:
        person = current
        others = [
            name for name in topics
            if name not in {None, current} and topics[name] - ignorable and not stays
        ]  # fmt: skip
        if (
            len(others) == 1
            and len(topics[others[0]]) >= 2
            and topics[others[0]] & deciding
            and not topics.get(None)
            and not topics.get(current)
        ):
            person, others, switched = others[0], [], True
        elif maybe is not None and maybe not in others and not stays:
            others = [maybe, *others]

    result = Attribution(person=person, switched=switched, others=tuple(others))
    for (_, is_question), line, caregivers in zip(cleaned, owned, care, strict=True):
        mine = [clause for clause, who in line if who in {None, person}]
        if mine:
            group = result.sentences if caregivers is None else result.hints
            group.append((mine, is_question))
        theirs = [clause for clause, who in line if others and who == others[0]]
        if theirs:
            result.about_other.append((theirs, is_question))
    return result
