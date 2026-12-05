"""密钥静态加密（2026-12-05 审计 P1）：渠道/模型设置/MCP/信号源的凭证不再明文落库。

Windows DPAPI（crypt32，ctypes 直调，不引入 pywin32 依赖）按当前用户加密——数据库或
备份包被复制到别处/别的账户时密钥不可解，用户重填即可。设计约束：

- 落库边界加密（store.save 系），加载边界解密（store.get/list/_all 系），业务层永远
  见明文：transport 头、MCP 鉴权、信号源采集不需要任何改动；
- 惰性迁移：reveal 对未加密的历史值原样放行（今天升级，明文老 key 照常工作），用户
  下次保存该凭证时自然转为密文；不做一次性批量迁移（少动生产数据）；
- protect 幂等（已是密文原样返回）——读写往返（record_test 等「读出再写回」路径）
  不会二次加密；
- reveal 失败（换机/换账户后解不开）返回空串并打 ERROR：模型调用会以鉴权失败显性
  报错，用户重填密钥即恢复；绝不把密文尾巴当明文发给上游。
"""
import base64
import ctypes
import logging
import sys

logger = logging.getLogger(__name__)

MARKER = 'dpapi1:'


class _DataBlob(ctypes.Structure):
    _fields_ = [('cbData', ctypes.c_ulong), ('pbData', ctypes.c_void_p)]


def _dpapi_call(input_bytes, protect):
    """CryptProtectData / CryptUnprotectData 的最小封装（本地账户作用域，无附加熵）。"""
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    blob_in = _DataBlob(len(input_bytes), ctypes.cast(ctypes.create_string_buffer(input_bytes, len(input_bytes)), ctypes.c_void_p))
    blob_out = _DataBlob()
    if protect:
        ok = crypt32.CryptProtectData(ctypes.byref(blob_in), 'jobscope', None, None, None, 0, ctypes.byref(blob_out))
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
    if not ok:
        return None
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def available():
    return sys.platform == 'win32'


def protect(value):
    """明文 → 密文（'dpapi1:<b64>'）。幂等：已是密文原样返回；空值原样返回；非 Windows 不加密。"""
    if not value or not isinstance(value, str) or value.startswith(MARKER) or not available():
        return value
    raw = _dpapi_call(value.encode('utf-8'), protect=True)
    if raw is None:
        logger.error('密钥加密失败（DPAPI CryptProtectData），本次按明文落库')
        return value
    return MARKER + base64.b64encode(raw).decode('ascii')


def reveal(value):
    """密文 → 明文；未加密的历史值原样放行（惰性迁移）；解密失败返回空串，绝不吐密文。"""
    if not value or not isinstance(value, str) or not value.startswith(MARKER):
        return value
    try:
        raw = base64.b64decode(value[len(MARKER):], validate=True)
    except Exception:
        logger.error('密文格式无效，按空密钥处理（请重新填写凭证）')
        return ''
    plain = _dpapi_call(raw, protect=False)
    if plain is None:
        logger.error('密钥解密失败（DPAPI CryptUnprotectData）——数据库可能来自其他 Windows 账户或机器，请重新填写凭证')
        return ''
    return plain.decode('utf-8', errors='replace')
