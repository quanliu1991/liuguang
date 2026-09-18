/** 剪贴板写入，带非 HTTPS / 旧浏览器降级。
 *
 * navigator.clipboard 仅在安全上下文（HTTPS/localhost）存在；
 * 内网 HTTP 部署下为 undefined，直接调用会抛 TypeError。
 */
export async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 走降级
  }
  try {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.style.position = 'fixed';
    textarea.style.opacity = '0';
    document.body.appendChild(textarea);
    textarea.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(textarea);
    return ok;
  } catch {
    return false;
  }
}
