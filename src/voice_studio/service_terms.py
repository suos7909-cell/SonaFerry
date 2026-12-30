"""开源版：不提供任何使用协议、许可弹窗或同意门槛。

本模块只保留少量版本常量供界面显示，正文刻意保持为空：
作者即软件持有者本人，分发与使用不需要接受任何协议条款。
"""

TERMS_VERSION = 'opensource'
TERMS_TITLE = '开源版'
TERMS_DATE = ''
SUPPORT_GROUP_NUMBER = ''
OFFICIAL_WEBSITE = ''


def terms_digest():
    return ''


def terms_html():
    return ''


def terms_text():
    return ''


def terms_payload():
    return {'version': TERMS_VERSION, 'title': TERMS_TITLE, 'sections': []}
