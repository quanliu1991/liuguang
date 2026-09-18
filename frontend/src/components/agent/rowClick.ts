// 行点击过滤：点击行内交互控件（按钮/链接/输入框/下拉等）不应改变智能体选中。
// 与给每个按钮逐个加 stopPropagation 相比，入口统一过滤不会随新增按钮而遗漏。
const INTERACTIVE_SELECTOR = [
  'button',
  'a',
  'input',
  'textarea',
  'select',
  'label',
  '.ant-select',
  '.ant-checkbox',
  '.ant-switch',
  '.ant-radio',
  '.ant-slider',
  '.ant-popover',
  '.ant-dropdown-menu-item',
  '[role="button"]',
].join(', ');

export function isInteractiveTarget(target: EventTarget | null): boolean {
  // SSR / node 测试环境下没有 Element
  if (typeof Element === 'undefined') return false;
  if (!(target instanceof Element)) return false;
  return Boolean(target.closest(INTERACTIVE_SELECTOR));
}
