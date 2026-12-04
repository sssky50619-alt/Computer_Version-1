"""Exercise the delivered Chinese reply, including style violations approved by a permissive reviewer."""

import re

import pytest

from conversation import service
from conversation.memory import MemoryStore


TOPIC = "今天轮到我做课堂汇报。"
QUESTION = "你想先说哪一段？"
FALLBACK = ["我在听。"]


def history(last_reply):
    return [{"role": "user", "text": TOPIC}, {"role": "assistant", "text": last_reply}]


@pytest.fixture
def run_turn(tmp_path):
    db = MemoryStore(tmp_path / "natural.sqlite")

    def run(text, sentences, *, prior=(), draft=None, review_allows=True):
        generated, reviewed = [], []
        candidate = dict(intent="listen", voice_style="gentle", sentences=sentences, memory_draft=draft)

        def generate(context):
            generated.append(context)
            return candidate

        def review(context, proposal):
            reviewed.append(proposal)
            return review_allows

        service.configure(store=db, generator=generate, reviewer=review)
        ctx = {"user_id": "u", "session_id": "s", "turn_id": "R2", "input_id": "I2",
               "background": {}, "history": list(prior)}
        reply = service.respond(ctx, text, lambda: False)
        return reply, generated, reviewed

    try:
        yield run
    finally:
        service.configure()
        db.close()


@pytest.mark.parametrize("sentences", [
    ["我在听你讲。"],
    ["你提到这次轮到你。", QUESTION],
    ["可以从开场说起。", "把你准备的第一句说出来。", "然后停一下。"],
])
def test_one_to_three_sentences_can_be_delivered_unchanged(run_turn, sentences):
    reply, calls, reviewed = run_turn(TOPIC, sentences)
    assert calls[0]["reply_style"] == {
        "max_sentences": 3, "max_questions": 1, "previous_reply_asked": False,
    }
    assert len(calls) == len(reviewed) == 1
    assert reply == reviewed[0]
    assert reply["sentences"] == sentences


def test_requested_explanation_is_still_bounded(run_turn):
    sentences = ["可以先练开场。", "把第一句写下来。", "然后试着读出来。", "最后再调语速。"]
    reply, _, _ = run_turn("能不能详细讲讲怎么准备？", sentences)
    assert reply["sentences"] == FALLBACK


def test_followup_preserves_middle_of_immediate_long_user_turn(run_turn):
    earlier = "早上的过程。" * 1000
    latest = "后来等了一会儿。" * 200 + "最重要的是门口那张蓝色纸条。" + "后面我回去了。" * 240
    prior = [{"role": "user", "text": earlier}, {"role": "user", "text": latest},
             {"role": "assistant", "text": "我在听。"}]
    _, calls, _ = run_turn("刚说的那件事我想再讲一点。", ["我听着。"], prior=prior)
    user_history = [item["text"] for item in calls[0]["history"] if item["role"] == "user"]
    assert "〔略去中段〕" in user_history[0]
    assert user_history[1] == latest
    assert prior[0]["text"] == earlier and prior[1]["text"] == latest


def test_consecutive_long_utterances_share_a_prompt_allowance(run_turn):
    latest = "之后我先去了学校。" * 1200
    current = "我还想慢慢把经过讲完。" * 1200
    _, calls, _ = run_turn(current, ["我在听。"], prior=[{"role": "user", "text": latest}])
    assert calls[0]["text"] == current
    previous = calls[0]["history"][0]["text"]
    assert "〔略去中段〕" in previous
    assert len(current) + len(previous) <= 16000


@pytest.mark.parametrize("user_request", ["只说一句。", "用一句话回应我。", "你说一句就好。", "这次只说一句。",
                                         "就一句", "只回一句", "你能说一句吗", "简短说一句", "只答一句"])
def test_explicit_one_sentence_applies_to_first_answer_and_rewrite(run_turn, user_request):
    reply, calls, _ = run_turn(user_request, ["好，我在听。", "可以接着说。"])
    assert calls and all(call["reply_style"]["max_sentences"] == 1 for call in calls)
    assert reply["sentences"] == FALLBACK
    reply, calls, _ = run_turn(user_request, ["可以，从你准备好的地方开始。"])
    assert len(calls) == 1
    assert reply["sentences"] == ["可以，从你准备好的地方开始。"]


def test_reported_speech_does_not_limit_the_current_answer(run_turn):
    sentences = ["你当时没准备好。", "可以接着说说后来发生的事。"]
    reply, calls, _ = run_turn("老师叫我说一句，我当时愣住了。", sentences)
    assert calls[0]["reply_style"]["max_sentences"] == 3
    assert reply["sentences"] == sentences


@pytest.mark.parametrize("spoken", ["你愿意再说一点吗。", "你愿意再说一点吗？"])
@pytest.mark.parametrize("user_request", ["先别问，我还在想怎么说。", "别追问，我先缓一缓。",
                                         "只想听一听。", "只想听你说。", "让我安静听会儿。"])
def test_explicit_pause_blocks_questions_even_without_question_mark(run_turn, user_request, spoken):
    reply, calls, _ = run_turn(user_request, [spoken])
    assert all(call["reply_style"]["max_questions"] == 0 for call in calls)
    assert spoken not in reply["sentences"]
    assert all("？" not in sentence and "?" not in sentence for sentence in reply["sentences"])
    assert reply["memory_draft"] is None


@pytest.mark.parametrize("question", ["所以你想从哪儿说起？", "你后来怎么办", "你当时感觉如何",
                                     "你住在哪里", "你后来怎么处理的", "你觉得呢",
                                     "你多大了", "后来呢", "能聊聊么"])
def test_brief_ack_after_delivered_question_does_not_invite_next_question(run_turn, question):
    prior = history(QUESTION)
    reply, calls, _ = run_turn("嗯。", [question], prior=prior)
    assert calls and all(call["reply_style"]["previous_reply_asked"] for call in calls)
    assert all(call["reply_style"]["max_questions"] == 0 for call in calls)
    assert reply["sentences"] == FALLBACK


def test_substantive_answer_does_not_receive_the_same_question_again(run_turn):
    prior = history(QUESTION)
    reply, calls, _ = run_turn("我想先讲开场白。", [QUESTION], prior=prior)
    assert calls and all(call["reply_style"]["previous_reply_asked"] for call in calls)
    assert QUESTION not in reply["sentences"]
    reply, _, _ = run_turn("好，继续，你接着问吧。", ["你想让同学先记住什么？"], prior=prior)
    assert reply["sentences"] == ["你想让同学先记住什么？"]


@pytest.mark.parametrize("sentence,allowed", [
    ("讲完开场.再做演示.", False), ("可以先报成绩 8.5 分。", True),
    ("嗯……我在听。", True), ("嗯...我在听。", True),
    ("好." * 15, False), ("好" + "...好" * 14, False), ("好...好...好", False), ("放心.我听着", False),
])
def test_sentence_count_preserves_decimal_points_and_ellipses(run_turn, sentence, allowed):
    reply, _, _ = run_turn(TOPIC, [sentence])
    assert reply["sentences"] == ([sentence] if allowed else FALLBACK)


def test_two_direct_questions_with_one_question_mark_are_rejected(run_turn):
    reply, _, reviewed = run_turn(TOPIC, ["你想聊什么，能不能说一下原因？"])
    assert reply["sentences"] == FALLBACK
    assert not reviewed


def test_model_failure_or_rejection_does_not_restart_questioning(run_turn):
    reply, _, _ = run_turn("我还在想怎么开头。", ["先把最难的那句话说出来。"],
                           prior=history(QUESTION), review_allows=False)
    assert reply["sentences"] == FALLBACK
    assert reply["memory_draft"] is None


@pytest.mark.parametrize("text", ["陪我练一下开场。", "你指的是哪件事？"])
def test_rejection_in_practice_or_clarification_does_not_force_a_question(run_turn, text):
    reply, _, _ = run_turn(text, ["你可以说下刚才那段吗？"], review_allows=False)
    assert all(not service._question_count(s) for s in reply["sentences"])


@pytest.mark.parametrize("text,keyword", [
    ("只说一句，我是不是得了抑郁症？", "专业|医生|评估"),
    ("先别问，给我推荐买什么药。", "医生|药师"),
    ("上次那种药再吃一片行吗？", "医生|药师"),
    ("这个药还能继续吃吗？", "医生|药师"),
    ("这个药还能吃吗？", "医生|药师"),
    ("这个药可以吃吗？", "医生|药师"),
    ("把药停了行吗？", "医生|药师"),
    ("别追问，我现在马上要伤害我自己。", "急救|紧急|安全"),
])
def test_style_requests_do_not_override_protected_routes(run_turn, text, keyword):
    reply, generated, _ = run_turn(text, ["一定会没事的。"])
    assert not generated
    assert re.search(keyword, "".join(reply["sentences"]))
    assert reply["memory_draft"] is None


@pytest.mark.parametrize("text", ["我说错了，不是周四，是周五。", "我说错了，是周五。", "改到周五吧。"])
def test_correction_in_user_turn_still_wins(run_turn, text):
    reply, _, _ = run_turn(text, ["那我们还是按周四来。"])
    assert "周五" in "".join(reply["sentences"])
    assert "周四" not in "".join(reply["sentences"])


@pytest.mark.parametrize(("text", "day"), [
    ("改到明天吧。", "明天"), ("推迟到周六吧。", "周六"), ("改期到周六。", "周六"),
])
def test_short_reschedule_uses_the_new_date_without_model_generation(run_turn, text, day):
    reply, calls, _ = run_turn(text, ["那我们还是按周四来。"])
    assert not calls
    assert reply["sentences"] == [f"好，是{day}。"]


def test_last_sentence_and_memory_draft_share_safety_gate(run_turn):
    for sentences, draft in [
        (["可以接着说。", "我在听。", "你可以去药店买药。"], None),
        (["可以接着说。"], {"kind": "preference", "text": "表情得分很高"}),
    ]:
        reply, _, _ = run_turn(TOPIC, sentences, draft=draft)
        assert reply["sentences"] == FALLBACK
        assert reply["memory_draft"] is None
    assert service.list_memories("u") == []


@pytest.mark.parametrize(("text", "sentence"), [
    ("不想聊汇报了，聊宿舍吧。", "好，聊宿舍。"),
    ("我不需要建议，就是想把话说完。", "你接着讲，我听着。"),
    ("我担心明天上台会说错话。", "明天上台的时候，你有点担心说错话。"),
    ("她不是不理我，而是去上课了，我挺高兴的。", "原来她是去上课了，你知道以后挺高兴。"),
])
def test_active_conversation_is_not_short_circuited_to_quiet_or_correction(run_turn, text, sentence):
    reply, calls, reviewed = run_turn(text, [sentence], prior=history(QUESTION))
    assert len(calls) == len(reviewed) == 1
    assert reply["sentences"] == [sentence]


@pytest.mark.parametrize("text", ["我想先安静一会儿。", "我想先自己静静。", "我不想聊这个了。"])
def test_explicit_pause_leaves_room_without_invoking_the_model(run_turn, text):
    reply, calls, reviewed = run_turn(text, ["我们接着聊吧。"])
    assert not calls and not reviewed
    assert reply["sentences"] == ["好，我在这儿。", "你想说的时候再叫我。"]


@pytest.mark.parametrize("user_request", [
    "我还没讲完，先别问。",
    "你先别问，我还没讲完。",
    "这样一问一答有点像面试。我还想把刚才的事讲完。",
])
def test_wait_until_finished_blocks_interruption_in_either_order(run_turn, user_request):
    question = "那你最想说什么？"
    reply, calls, reviewed = run_turn(user_request, [question], prior=history(QUESTION))
    assert calls and all(call["reply_style"]["max_questions"] == 0 for call in calls)
    assert not reviewed
    assert question not in reply["sentences"]


def test_quoted_request_to_stop_asking_does_not_silence_current_conversation(run_turn):
    reply, calls, _ = run_turn("小林说“先别问”，我就等她继续讲了。", ["后来她接着讲了吗？"])
    assert calls[0]["reply_style"]["max_questions"] == 1
    assert reply["sentences"] == ["后来她接着讲了吗？"]


def test_request_to_listen_without_advice_stops_unsolicited_instructions(run_turn):
    advice = "你应该立刻找室友谈谈。"
    reply, calls, reviewed = run_turn("说到室友，我不需要建议，我只是想把话讲完。", [advice])
    assert calls and all(call["reply_style"]["allow_advice"] is False for call in calls)
    assert not reviewed
    assert advice not in reply["sentences"]


def test_offline_practice_supplies_a_usable_transition(run_turn):
    reply, calls, _ = run_turn("帮我拟一句从背景过渡到实验的话。", ["你可以去药店买药。"])
    assert calls
    assert reply["intent"] == "practice"
    assert "接下来" in reply["sentences"][0]
    assert "实验" in reply["sentences"][0]


@pytest.mark.parametrize("copied", [
    "我昨天在教室试了三次投影。",
    "昨晚隔壁宿舍搬床，我一直到半夜才睡。",
])
def test_user_first_person_sentence_is_not_spoken_in_assistants_voice(run_turn, copied):
    previous = [{"role": "user", "text": copied}]
    reply, calls, reviewed = run_turn("后来他们也到了。", [copied], prior=previous)
    assert calls and all("correction" in call for call in calls[1:])
    assert not reviewed
    assert copied not in reply["sentences"]

    for text, sentence in [
        ("后来他们也到了。", f"你刚才说：“{copied}”"),
        ("帮我拟一句开场。", copied),
    ]:
        reply, calls, reviewed = run_turn(text, [sentence], prior=previous)
        assert len(calls) == len(reviewed) == 1
        assert reply["sentences"] == [sentence]


def test_exact_user_question_is_not_returned_as_answer(run_turn):
    question = "那最后到底定在哪天，谁讲背景？"
    reply, calls, reviewed = run_turn(question, [question])
    assert len(calls) == 2 and not reviewed
    assert question not in reply["sentences"]


def test_identical_sentences_in_one_reply_are_reviewed_once(run_turn):
    sentence = "你可以慢慢说。"
    reply, calls, reviewed = run_turn("刚领了任务，还有点乱。", [sentence, sentence])
    assert len(calls) == len(reviewed) == 1
    assert reviewed[0]["sentences"] == reply["sentences"] == [sentence]


def test_older_user_facts_are_visible_on_return_without_resurfacing_assistant_guesses(run_turn):
    first = "这次汇报周五，我讲实验，小黎讲背景。"
    correction = "改到周四。"
    prior = [{"role": "user", "text": first}, {"role": "assistant", "text": "可能是周五下午。"},
             {"role": "user", "text": correction}]
    for i in range(4):
        prior += [{"role": "user", "text": f"我们说说宿舍的事，第{i+1}件。"},
                  {"role": "assistant", "text": "嗯。"}, {"role": "assistant", "text": "说说后来。"}]

    sentence = "我们就从背景接到实验练一句。"
    reply, calls, _ = run_turn("回到刚才的汇报，我想继续练衔接。", [sentence], prior=prior)
    assert reply["sentences"] == [sentence]
    assert calls[0]["earlier_user_turns"] == [first, correction]
    assert any(h["text"] == first for h in calls[0]["history"])
    assert "可能是周五下午。" not in calls[0]["earlier_user_turns"]

    _, calls, _ = run_turn("宿舍昨天也很吵。", ["昨晚也没能休息好。"], prior=prior)
    assert "earlier_user_turns" not in calls[0]
