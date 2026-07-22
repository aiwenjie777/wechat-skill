"""朋友圈（SNS）查询命令 — 只读取当前账号本机已经同步的数据。"""

import sqlite3
import xml.etree.ElementTree as ET
import re
from contextlib import closing
from datetime import datetime

import click

from ..core.contacts import get_contact_full, get_contact_names
from ..output.formatter import output


def _find_text(element, path):
    """安全读取 XML 节点文本。"""
    node = element.find(path)
    return (node.text or '').strip() if node is not None and node.text else ''


_NUMERIC_ENTITY = re.compile(r'&#(?P<value>x[0-9a-fA-F]+|[0-9]+);')


def _sanitize_xml(content):
    """替换 XML 1.0 不允许的数值实体，避免一条异常字符丢弃整条朋友圈。"""
    def replace(match):
        raw = match.group('value')
        value = int(raw[1:], 16) if raw.startswith('x') else int(raw)
        valid = value in (0x9, 0xA, 0xD) or 0x20 <= value <= 0xD7FF or 0xE000 <= value <= 0xFFFD or 0x10000 <= value <= 0x10FFFF
        return match.group(0) if valid else '\uFFFD'

    return _NUMERIC_ENTITY.sub(replace, content)


def _format_time(value):
    try:
        return datetime.fromtimestamp(int(value)).strftime('%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError, OSError, OverflowError):
        return ''


def _parse_media(timeline, include_media_urls):
    media = []
    for item in timeline.findall('./ContentObject/mediaList/media'):
        entry = {
            'id': _find_text(item, 'id'),
            'type': _find_text(item, 'type'),
            'sub_type': _find_text(item, 'sub_type'),
        }
        if include_media_urls:
            entry['thumbnail_url'] = _find_text(item, 'thumb')
            entry['url'] = _find_text(item, 'url')
        media.append(entry)
    return media


def _parse_interactions(timeline, names):
    likes = []
    for node in timeline.findall('./like_user_list/*'):
        username = _find_text(node, 'username') or (node.text or '').strip()
        if username:
            likes.append({'username': username, 'name': names.get(username, username)})

    comments = []
    for node in timeline.findall('./user_comment'):
        username = _find_text(node, 'username')
        nickname = _find_text(node, 'nickname')
        comments.append({
            'username': username,
            'name': names.get(username, nickname or username),
            'content': _find_text(node, 'content') or _find_text(node, 'comment'),
            'time': _format_time(_find_text(node, 'create_time')),
            'reply_to': _find_text(node, 'ref_comment_id'),
        })
    return likes, comments


def _parse_moment(tid, username, content, names, include_interactions, include_media_urls):
    root = ET.fromstring(_sanitize_xml(content))
    timeline = root.find('.//TimelineObject')
    if timeline is None:
        raise ValueError('缺少 TimelineObject')

    media = _parse_media(timeline, include_media_urls)
    likes, comments = _parse_interactions(timeline, names)
    result = {
        'id': tid,
        'username': username,
        'contact': names.get(username, username),
        'time': _format_time(_find_text(timeline, 'createTime')),
        'content': _find_text(timeline, 'contentDesc'),
        'media_count': len(media),
        'media_types': [item['type'] for item in media if item['type']],
        'like_count': len(likes),
        'comment_count': len(comments),
        'is_private': _find_text(timeline, 'private') == '1',
    }
    if media:
        result['media'] = media
    if include_interactions:
        result['likes'] = likes
        result['comments'] = comments
    return result


def _resolve_contacts(queries, full_contacts):
    """将 wxid 或名称解析为一个或多个联系人，保留同名联系人。"""
    resolved = []
    seen = set()
    for query in queries:
        query_lower = query.lower()
        matches = [
            item for item in full_contacts
            if query_lower == item.get('username', '').lower()
            or query_lower in item.get('nick_name', '').lower()
            or query_lower in item.get('remark', '').lower()
        ]
        if not matches and query not in seen:
            resolved.append({'username': query, 'nick_name': '', 'remark': ''})
            seen.add(query)
        for item in matches:
            username = item['username']
            if username not in seen:
                resolved.append(item)
                seen.add(username)
    return resolved


@click.command('moments')
@click.option('--contact', 'contacts', multiple=True, required=True,
              help='联系人昵称、备注或 wxid；可重复传入。同名联系人会一并匹配。')
@click.option('--limit', default=100, show_default=True,
              help='每个联系人的最多返回条数；传 0 导出全部本机已同步记录。')
@click.option('--include-interactions', is_flag=True,
              help='附带点赞名单与评论正文。')
@click.option('--include-media-urls', is_flag=True,
              help='附带媒体 URL；默认只输出媒体类型和数量。')
@click.option('--format', 'fmt', default='json', type=click.Choice(['json', 'text']))
@click.pass_context
def moments(ctx, contacts, limit, include_interactions, include_media_urls, fmt):
    """读取当前账号本机已同步的朋友圈，不联网、不抓取未同步历史。

    \b
    示例:
      wechat-cli moments --contact "梁靠谱" --limit 0
      wechat-cli moments --contact wxid_xxx --include-interactions
      wechat-cli moments --contact wxid_a --contact wxid_b --format text
    """
    app = ctx.obj
    sns_path = app.cache.get('sns/sns.db')
    if not sns_path:
        click.echo('错误: 无法访问 sns/sns.db；请先在微信内浏览目标联系人的朋友圈。', err=True)
        ctx.exit(3)

    names = get_contact_names(app.cache, app.decrypted_dir)
    targets = _resolve_contacts(contacts, get_contact_full(app.cache, app.decrypted_dir))
    usernames = [item['username'] for item in targets]
    if not usernames:
        click.echo('错误: 未找到匹配的联系人。', err=True)
        ctx.exit(2)

    placeholders = ','.join('?' * len(usernames))
    sql = f'SELECT tid, user_name, content FROM SnsTimeLine WHERE user_name IN ({placeholders}) ORDER BY tid DESC'
    records_by_user = {username: [] for username in usernames}
    parse_errors = 0
    with closing(sqlite3.connect(sns_path)) as conn:
        for tid, username, content in conn.execute(sql, usernames):
            if limit and len(records_by_user[username]) >= limit:
                continue
            try:
                records_by_user[username].append(_parse_moment(
                    tid, username, content, names, include_interactions, include_media_urls
                ))
            except (ET.ParseError, TypeError, ValueError):
                parse_errors += 1

    results = []
    for target in targets:
        username = target['username']
        results.append({
            'username': username,
            'contact': names.get(username, target.get('remark') or target.get('nick_name') or username),
            'count': len(records_by_user[username]),
            'moments': records_by_user[username],
        })

    payload = {
        'source': 'local sns.db (only data already synced by WeChat)',
        'contacts': results,
        'parse_errors': parse_errors,
    }
    if fmt == 'json':
        output(payload, 'json')
        return

    lines = []
    for contact in results:
        lines.append(f"{contact['contact']} ({contact['username']}): {contact['count']} 条")
        for item in contact['moments']:
            lines.append(f"[{item['time']}] {item['content']}")
            lines.append(f"  媒体: {item['media_count']}，点赞: {item['like_count']}，评论: {item['comment_count']}")
    if parse_errors:
        lines.append(f'解析失败: {parse_errors} 条')
    output('\n'.join(lines) if lines else '没有找到已同步的朋友圈记录。', 'text')
