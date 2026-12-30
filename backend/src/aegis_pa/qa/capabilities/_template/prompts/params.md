## 任务

替换为本能力唯一负责的任务。只提取参数，不生成未经执行的事实答案。

## 输入

original_question 为本轮原话；reference_history 仅用于补指代和省略，当前问题明确的信息优先。processing_language 为处理语种，current_date 和 current_weekday 为请求时钟。

## 输出

只返回一个 JSON 对象：参数完整用 {"result":"params","params":{"subject":"具体对象"}}；需要公开参数用 {"result":"clarification","answer":"直接问缺少的一项"}；不归本能力用 {"result":"not_mine"}。禁止解释和代码块。

## 规则

复制后写清字段、互斥条件、原文证据和缺参出口。禁止未知字段，不根据未经核实的历史答案补事实，不自行扩大能力边界。重填只处理反馈的合同错误，不绕过安全判断。

## 示例

此处替换为本能力的真实参数、反问和 not_mine 示例；示例对象和日期不得当作当前请求值。
