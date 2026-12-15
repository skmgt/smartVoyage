# -*- Coding:UTF-8 -*- #
"""
@filename:main.py
@author:skmgt
@time:2026-12-13

命令行对话入口，同时被 app.py 作为“对话引擎”复用。
主链路：用户输入 → LLM 意图识别 → 路由到 A2A Agent → MCP 查询 → LLM 总结 → 回复。
规划相关能力不在这里，而是由 planner/ 独立提供（/api/plan）。
"""
import asyncio
import json
import uuid
from datetime import datetime, timedelta
import pytz
import re
from python_a2a import AgentNetwork, TextContent, Message, MessageRole, Task
from langchain_openai import ChatOpenAI

from config import Config
from create_logger import logger
from main_prompts import SmartVoyagePrompts

conf = Config()

# ---------------- 追问选项协议 ----------------
# 助手回复末尾可以带一行 [[options: A|B|C]]，由 app.py 解析成可点击按钮，
# 用户点一下就能回复，不用再到输入框里手打。该标记不会写进对话历史。
_OPTIONS_RE = re.compile(r"\[\[options:\s*([^\]]+?)\s*\]\]")


def split_options(text):
    """从回复文本里剥离选项标记，返回 (纯文本, 选项列表)"""
    text = text or ""
    options = []
    for match in _OPTIONS_RE.finditer(text):
        options.extend([item.strip() for item in match.group(1).split("|") if item.strip()])
    return _OPTIONS_RE.sub("", text).strip(), options


def with_options(text, options):
    """给回复追加选项标记，自动去重并保持顺序"""
    seen, unique = set(), []
    for option in (options or []):
        option = (option or "").strip()
        if option and option not in seen:
            seen.add(option)
            unique.append(option)
    if not unique:
        return text
    return f"{text}\n\n[[options: {'|'.join(unique)}]]"


# 偏好追问标记：票务服务会带上 [[ask: {...}]]，前端据它渲染「选项 + 其他」弹框。
# 注意 JSON 里的选项对象自带 }，不能用非贪婪正则截取，这里改成 raw_decode 精确读取。
_ASK_PREFIX = "[[ask:"


def split_ask(text):
    """剥离 [[ask: {...}]] 标记，返回 (纯文本, 问题字典或 None)"""
    text = text or ""
    start = text.find(_ASK_PREFIX)
    if start == -1:
        return text, None

    body = text[start + len(_ASK_PREFIX):].lstrip()
    try:
        ask, end = json.JSONDecoder().raw_decode(body)
    except ValueError:
        return text, None

    rest = body[end:]
    close = rest.find("]]")
    if close == -1 or not isinstance(ask, dict):
        return text, None
    cleaned = (text[:start] + rest[close + 2:]).strip()
    return cleaned, ask


def with_ask(text, ask):
    """把问题字典重新附加到文本末尾"""
    if not ask:
        return text
    return f"{text}\n\n[[ask: {json.dumps(ask, ensure_ascii=False)}]]"


def clean_text(text):
    """去掉所有内部标记（options / ask），用于写入对话历史"""
    text, _ = split_ask(text)
    text, _ = split_options(text)
    return text


# 追问弹框的回答通常很短（「二等座」「500 以内」「上午出发」），
# 意图模型容易把它当成不完整的新问题再追问一次，这里直接识别成票务追问。
_TICKET_ANSWER_RE = re.compile(
    r"上午|下午|晚上|出发|预算|以内|不限|二等座|一等座|商务座|"
    r"硬座|硬卧|软卧|经济舱|高铁|火车|航班|机票"
)
_TICKET_CONTEXT_RE = re.compile(r"火车|高铁|车票|机票|航班|席别|预算|几点出发")
# 明显是别的主题（天气/景点/酒店…）时不要抢走，交给正常意图识别
_OTHER_TOPIC_RE = re.compile(r"天气|气温|下雨|景点|酒店|住宿|美食|餐厅|攻略|门票|路线|行程")


def is_ticket_answer(prompt):
    """判断这条消息是否只是在回答票务追问（短答 + 最近聊过票务）"""
    text = (prompt or "").strip()
    if not text or len(text) > 20 or not _TICKET_ANSWER_RE.search(text):
        return False
    if _OTHER_TOPIC_RE.search(text):
        return False
    # 当前这句已经写进 conversation_history，比较时要去掉，只看之前的上下文
    lines = [line for line in conversation_history.splitlines() if line.strip()]
    recent = "\n".join(lines[-9:-1])
    return bool(_TICKET_CONTEXT_RE.search(recent))


def date_options():
    """今天 / 明天 / 后天三个日期快捷选项（Asia/Shanghai）"""
    today = datetime.now(pytz.timezone("Asia/Shanghai")).date()
    labels = ("今天", "明天", "后天")
    return [f"{labels[index]} {(today + timedelta(days=offset)).strftime('%Y-%m-%d')}"
            for index, offset in enumerate((0, 1, 2))]


def guess_options(text):
    """按追问内容推测该给哪些快捷选项（日期 / 交通方式 / 席别）"""
    text = text or ""
    options = []
    if re.search(r"哪天|日期|几号|什么时候|何时|周[一二三四五六日天]", text):
        options.extend(date_options())
    if re.search(r"飞机|航班|机票|高铁|火车|动车|交通|出行方式", text):
        options.extend(["飞机", "高铁", "两者都可"])
    if re.search(r"席别|座位|卧铺|商务座|一等座|二等座", text):
        options.extend(["二等座", "一等座", "商务座"])
    return options


# 初始化全局变量，用于模拟会话状态   这些变量替换了Streamlit的session_state
messages = []  # 存储对话历史消息列表，每个元素为字典{"role": "user/assistant", "content": "消息内容"}
agent_network = None  # 代理网络实例
llm = None  # 大语言模型实例
agent_urls = {}  # 存储代理的URL信息字典
conversation_history = ""  # 存储整个对话历史字符串，用于意图识别


# 初始化代理网络和相关组件   此部分在脚本启动时执行一次，模拟Streamlit的初始化
def initialize_system():
    """
    初始化系统组件，包括代理网络、路由器、LLM和会话状态
    核心逻辑：构建AgentNetwork，添加代理，创建路由器和LLM
    """
    global agent_network, llm, agent_urls, conversation_history
    # 存储代理URL信息，便于查看
    agent_urls = {
        "WeatherQueryAssistant": "http://localhost:5005",  # 天气代理URL
        "TicketQueryAssistant": "http://localhost:5006",  # 票务代理URL
        "TicketOrderAssistant": "http://localhost:5007" # 票务预定URL
    }
    # 创建代理网络
    network = AgentNetwork(name="旅行助手网络")
    network.add("WeatherQueryAssistant", "http://localhost:5005")
    network.add("TicketQueryAssistant", "http://localhost:5006")
    network.add("TicketOrderAssistant", "http://localhost:5007")
    agent_network = network

    # 加载配置并创建LLM
    llm = ChatOpenAI(
        model=conf.model_name,
        api_key=conf.api_key,
        base_url=conf.base_url,
        temperature=0.1
    )

    # 初始化对话历史为空字符串
    conversation_history = ""
# 意图识别agent
def intent_agent(user_input):
    """调用 LLM 识别意图并改写查询。

    Args:
        user_input: 用户本轮原始输入。

    Returns:
        (intents, user_queries, follow_up_message) 三元组：
        - intents: 意图列表，如 ["weather", "train"]；
        - user_queries: 意图 → 结合上下文改写后的查询；
        - follow_up_message: 需要追问或直接回复的文本，空串表示无需追问。

    Raises:
        json.JSONDecodeError: 模型没有按约定输出 JSON 时由上层兜底。
    """
    global conversation_history, llm

    # 创建意图识别链：提示模板 + LLM
    chain = SmartVoyagePrompts.intent_prompt() | llm

    # 调用LLM进行意图识别
    current_date = datetime.now(pytz.timezone('Asia/Shanghai')).strftime('%Y-%m-%d')  # 获取当前日期（Asia/Shanghai时区）
    intent_response = chain.invoke(
        {"conversation_history": '\n'.join(conversation_history.split("\n")[-6:]), "query": user_input,
         "current_date": current_date}).content.strip()
    logger.info(f"意图识别原始响应: {intent_response}")

    # 清理响应：移除可能的Markdown代码块标记
    intent_response = re.sub(r'^```json\s*|\s*```$', '', intent_response).strip()
    logger.info(f"清理后响应: {intent_response}")
    intent_output = json.loads(intent_response)
    # 提取意图、改写问题和追问消息
    intents = intent_output.get("intents", [])
    user_queries = intent_output.get("user_queries", {})
    follow_up_message = intent_output.get("follow_up_message", "")
    logger.info(f"intents: {intents}||user_queries: {user_queries}||follow_up_message: {follow_up_message} ")

    return intents, user_queries, follow_up_message

# 处理用户输入的核心函数
# 此函数模拟Streamlit的输入处理逻辑，包括意图识别、路由和响应生成
def process_user_input(prompt):
    """
    处理用户输入：识别意图、调用代理、生成响应
    核心逻辑：使用LLM进行意图识别，根据意图路由到相应代理或直接生成内容
    """
    global messages, conversation_history, llm
    # 添加用户消息到历史
    messages.append({"role": "user", "content": prompt})
    conversation_history += f"\nUser: {prompt}"

    print("正在分析您的意图...")
    try:
        # 意图识别过程：追问弹框的短答直接当票务问题，避免模型再追问一次
        if is_ticket_answer(prompt):
            logger.info("识别为票务追问回答，跳过意图识别直接走票务代理")
            intents, user_queries, follow_up_message = ["ticket"], {"ticket": prompt}, ""
        else:
            intents, user_queries, follow_up_message = intent_agent(prompt)

        # 票务意图下模型仍可能只追问「哪天出行」：按约定缺日期默认查明天，
        # 这类追问直接忽略，继续走查询，避免来回多轮。
        if follow_up_message and any(i in ("flight", "train") for i in intents):
            asks_date = re.search(r"哪天|日期|几号|什么时候|何时|出行时间", follow_up_message)
            asks_place = re.search(r"出发|目的地|从哪|到哪|起点|终点|城市", follow_up_message)
            if asks_date and not asks_place:
                logger.info("票务意图仅追问日期，忽略追问，按默认日期查询")
                follow_up_message = ""

        # 根据意图输出生成响应
        if "out_of_scope" in intents:
            # 如果意图超出范围，返回大模型直接回复
            response = follow_up_message
            conversation_history += f"\nAssistant: {clean_text(response)}"
        elif follow_up_message != "":
            # 有追问消息：按追问内容附上日期/交通等快捷选项，用户点一下即可
            response = with_options(follow_up_message, guess_options(follow_up_message))
            conversation_history += f"\nAssistant: {clean_text(response)}"  # 更新历史
        else: # 处理有效意图
            responses = []  # 存储每个意图的响应列表
            routed_agents = []  # 记录路由到的代理列表

            # 机票 + 火车同时命中时合并成一次票务查询：两者走同一个代理，
            # 分开调用会得到两段重复回复和两套快捷选项，体验很差。
            # 合并后交给票务服务按 transport=both 一次性查询火车 + 航班。
            ticket_intents = [i for i in intents if i in ("flight", "train")]
            tasks = []      # [(意图, 改写后的查询)]
            if len(ticket_intents) > 1:
                base_query = next((user_queries.get(i) for i in ticket_intents
                                   if user_queries.get(i)), prompt)
                tasks.append(("ticket", f"{base_query}（机票和高铁/火车都查）"))
            else:
                # 只命中一个（flight 或 train）时按原意图单独查询
                tasks.extend((i, user_queries.get(i)) for i in ticket_intents)
            tasks.extend((i, user_queries.get(i)) for i in intents
                         if i not in ("flight", "train"))

            for intent, query_str in tasks:
                logger.info(f"处理意图：{intent}")
                # 根据意图确定代理名称
                if intent == "weather":
                    agent_name = "WeatherQueryAssistant"
                elif intent in ("flight", "train", "ticket"):
                    agent_name = "TicketQueryAssistant"
                elif intent == "order":
                    agent_name = "TicketOrderAssistant"
                else:
                    agent_name = None

                # 不同意图处理方式
                if intent == "attraction":
                    # 对于景点推荐，直接使用LLM生成
                    chain = SmartVoyagePrompts.attraction_prompt() | llm
                    rec_response = chain.invoke({"query": prompt}).content.strip()
                    responses.append(rec_response)
                elif agent_name:
                    # 票务预订功能尚未开发，直接提示，避免请求不存在的服务
                    if agent_name == "TicketOrderAssistant":
                        responses.append("票务预订功能正在开发中，当前仅支持天气、票务查询和景点推荐。")
                        routed_agents.append(agent_name)
                        continue

                    # 对于代理意图，则调用代理
                    # 1）获取问题（已在上面的 tasks 里改写完毕）
                    logger.info(f"{agent_name} 查询：{query_str}")
                    # 2）获取代理实例
                    agent = agent_network.get_agent(agent_name)
                    # 票务查询要等 12306 / 飞常准，A2A 客户端默认 30 秒超时后会换端点重试，
                    # 同一个问题被处理两次会让追问进度错乱，这里放宽到 180 秒。
                    if agent is not None and hasattr(agent, "timeout"):
                        agent.timeout = 180
                    # 3）构建历史对话信息+新查询，然后调用代理
                    chat_history = '\n'.join(conversation_history.split("\n")[-7:-1]) + f'\nUser: {query_str}'
                    message = Message(content=TextContent(text=chat_history), role=MessageRole.USER)
                    task = Task(id="task-" + str(uuid.uuid4()), message=message.to_dict())
                    raw_response = asyncio.run(agent.send_task_async(task))
                    logger.info(f"{agent_name} 原始响应: {raw_response}") # 记录原始响应日志
                    # 4）处理结果
                    if raw_response.status.state == 'completed':  # 正常结果
                        agent_result = raw_response.artifacts[0]['parts'][0]['text']
                    else:  # 异常结果
                        agent_result = raw_response.status.message['content']['text']

                    # 根据代理类型总结响应
                    if agent_name == "WeatherQueryAssistant":
                        chain = SmartVoyagePrompts.summarize_weather_prompt() | llm
                        final_response = chain.invoke({"query": query_str, "raw_response": agent_result}).content.strip()
                    elif agent_name == "TicketQueryAssistant":
                        # 票务 A2A 可能在文本里带了快捷选项 / 追问弹框标记，先剥离再处理。
                        agent_result, agent_options = split_options(agent_result)
                        agent_result, agent_ask = split_ask(agent_result)

                        if agent_ask:
                            # 追问就是一句问题，没必要再交给 LLM 总结（还会被改写成废话），
                            # 也不要再叠一排 chips，弹框已经给了选项。
                            final_response = agent_result
                        else:
                            chain = SmartVoyagePrompts.summarize_ticket_prompt() | llm
                            final_response = chain.invoke({"query": query_str, "raw_response": agent_result}).content.strip()
                            final_response = with_options(final_response,
                                                          agent_options or guess_options(final_response))
                        final_response = with_ask(final_response, agent_ask)
                    else :
                        final_response = agent_result

                    # 总结模型偶尔会返回空文本，直接退回原始结果，避免前端出现空气泡
                    if not (final_response or "").strip():
                        final_response = agent_result

                    # 5）添加到历史
                    responses.append(final_response)  # 添加到响应列表
                    routed_agents.append(agent_name)  # 记录路由代理
                else:
                    # 不支持的意图
                    responses.append("暂不支持此意图。")

            # 组合所有响应
            response = "\n\n".join(responses)
            if routed_agents:
                logger.info(f"路由到代理：{routed_agents}")
            conversation_history += f"\nAssistant: {clean_text(response)}"  # 更新历史（不含标记）

        # 输出助手响应（模拟Streamlit的显示）
        print(f"\n助手回复：\n{response}\n")  # 打印响应
        # 添加到消息历史
        messages.append({"role": "assistant", "content": response})

    except json.JSONDecodeError as json_err:
        # 处理JSON解析错误
        logger.error(f"意图识别JSON解析失败")
        error_message = f"意图识别JSON解析失败：{str(json_err)}。请重试。"
        print(f"\n助手回复：\n{error_message}\n")  # 打印错误
        messages.append({"role": "assistant", "content": error_message})
    except Exception as e:
        # 处理其他异常
        logger.error(f"处理异常: {str(e)}")
        error_message = f"处理失败：{str(e)}。请重试。"
        print(f"\n助手回复：\n{error_message}\n")  # 打印错误
        messages.append({"role": "assistant", "content": error_message})

# 显示代理卡片信息
# 此函数模拟Streamlit的右侧Agent Card，打印代理详情
def display_agent_cards():
    """
    显示所有代理的卡片信息，包括技能、描述、地址和状态
    核心逻辑：遍历代理网络，获取并打印卡片内容
    """
    print("\n🛠️ Agent Cards:")
    for agent_name in agent_network.agents.keys():
        # 获取代理卡片
        agent_card = agent_network.get_agent_card(agent_name)
        agent_url = agent_urls.get(agent_name, "未知地址")
        print(f"\n--- Agent: {agent_name} ---")
        print(f"技能: {agent_card.skills}")
        print(f"描述: {agent_card.description}")
        print(f"地址: {agent_url}")
        print(f"状态: 在线")  # 固定状态为在线

# 主函数：脚本入口
# 初始化系统并进入交互循环
if __name__ == "__main__":
    # 初始化系统
    initialize_system()
    print("🤖 基于A2A的SmartVoyage旅行智能助手")
    print("欢迎体验智能对话！输入问题，按回车提交；输入'quit'退出；输入'cards'查看代理卡片。")

    # 显示初始代理卡片
    display_agent_cards()

    # 交互循环：模拟Streamlit的连续输入
    while True:
        # 获取用户输入
        prompt = input("\n请输入您的问题: ").strip()
        if prompt.lower() == 'quit':
            print("感谢使用SmartVoyage！再见！")
            break
        elif prompt.lower() == 'cards':  # 查看卡片条件
            display_agent_cards()  # 重新显示卡片
            continue
        elif not prompt:  # 空输入跳过
            continue
        else:
            # 处理输入
            process_user_input(prompt)  # 调用核心处理函数

    # 脚本结束时打印页脚信息
    print("\n---")
    print("Powered by 黑马程序员 | 基于Agent2Agent的旅行助手系统 v2.0")