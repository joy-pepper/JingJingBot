"""NapCat 协议身份展示：账号来自协议，群备注只作为经过转义的显示文字。"""
import json
import unicodedata


_FORMAT_MARKS = set('[]{}<>|#@`"\'：:【】（）()「」『』《》&*_')


def safe_name(value, limit=100):
    """保留普通名字；折叠换行，转义控制/双向/零宽字符和可伪造段落的分隔符。"""
    pieces, size = [], 0
    for char in unicodedata.normalize('NFKC', str(value or '')):
        category = unicodedata.category(char)
        if char.isspace():
            piece = ' '
        elif category.startswith('C') or char in _FORMAT_MARKS:
            piece = '\\u%04x' % ord(char) if ord(char) <= 0xffff else '\\U%08x' % ord(char)
        else:
            piece = char
        if size + len(piece) > limit:
            break
        pieces.append(piece)
        size += len(piece)
    return ' '.join(''.join(pieces).split())


def quoted_name(value):
    return json.dumps(safe_name(value), ensure_ascii=False)


def sender_header(world, sender, user, name, *, group):
    """每条消息自带身份，不能用一个全局“最近发言者”污染其他 Session。"""
    code = world.ids.person_code(user)
    relations = world.relations
    known = relations.get(user) or {}
    contact = known.get('nickname') if not known.get('is_member') else ''
    owner = getattr(relations, 'owner', '')
    if owner:
        owner = world.aliases.resolve(owner)
    matches = ('是' if user == owner else '否') if owner else '未配置'
    return ('【NapCat发言者】%s；QQ号（协议确认）：%s；是否为当前管理员：%s；通讯录称呼：%s；%s：%s\n'
            % (code, sender, matches, quoted_name(contact or '未建立全局档案'),
               '群备注' if group else 'QQ昵称', quoted_name(name)))
