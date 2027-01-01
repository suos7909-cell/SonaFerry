"""Public product metadata; installed versions come from the publisher manifest."""
import json
import re
import sys
from pathlib import Path

SOURCE_VERSION = '2.0.0'
POLICY_VERSION = '2026-10-18'
CLIENT_TEST_NOTICE = '客户端功能验收版：独立声卡尚未通过 Windows 驱动信任与实机验收，当前未开放安装。'


def isolated_test_profile():
    if not getattr(sys,'frozen',False):return {}
    try:
        value=json.loads((Path(sys.executable).resolve().parent/'data/release-profile.json').read_text(encoding='utf-8'))
        version=value.get('version')
        if (isinstance(version,str) and re.fullmatch(r'\d+\.\d+\.\d+-test-\d{8}',version)
                and version==installed_version() and value==dict(schema='voxmod-isolated-client-test-v1',
                profile='client-audit-test',channel='preview',version=version,production_approved=False,
                independent_driver_ready=False,notice=CLIENT_TEST_NOTICE)):return value
    except (OSError,ValueError,TypeError,AttributeError):pass
    return {}


def default_user_data_name():
    return 'VoxModClientAuditTest' if isolated_test_profile() else 'VoxModLocal'


def test_release_notice():
    return str(isolated_test_profile().get('notice',''))

def installed_version():
    if getattr(sys, 'frozen', False):
        try:
            value = json.loads((Path(sys.executable).resolve().parent / 'release-manifest.json').read_text(encoding='utf-8'))['build']
            if isinstance(value, str) and re.fullmatch(r'\d+\.\d+\.\d+(?:[-.][a-zA-Z0-9.-]+)?', value):
                return value
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return '版本信息未就绪'
    return SOURCE_VERSION


SAFETY_SUMMARY = '仅供合法娱乐与创作，禁止诈骗、冒充身份、骚扰、侵权及任何违法犯罪活动。'
SAFETY_DETAILS = (
    '请尊重他人的声音与身份，不得冒用他人身份或制作误导内容。'
    '公开发布或直播变声内容时，应遵守平台规则并按要求声明生成合成属性。'
    '使用者因违法使用本软件产生的行为及后果，应依法承担相应责任；本软件不支持此类行为。'
)
PRIVACY_DETAILS = (
    ('本地语音处理', '变声在你的电脑处理麦克风，默认不上传原始语音或变声录音。只有主动录制时才把录音保存到你选择的本地位置。'),
    ('完全离线运行', '本软件不建立任何账户体系，运行期不向任何服务器发起连接、同步或校验请求。'),
    ('按需打开的链接', '主动打开的外部链接（如项目仓库）会进入相应第三方页面，第三方按其自身规则处理信息。软件不会自动向第三方发送你的音频。'),
    ('诊断信息', '诊断由你主动导出，不包含原始录音。'),
    ('本地保存', '收藏、备注、个人参数与日志保存在本机用户目录，可由你随时查看与删除。'),
)
