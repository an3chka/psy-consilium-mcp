"""Streamlit entry point for the final classroom assignment."""

import streamlit as st
from dotenv import load_dotenv

from psy_reference.demo import QUESTIONS
from psy_reference.harness import STOP_MESSAGES, Turn
from psy_reference.services import model_configured

load_dotenv()
st.set_page_config(page_title="PsyReference · STAR*D", page_icon="📚", layout="wide")
st.title("PsyReference")
st.caption("Учебный справочник по исследованию депрессии STAR*D")
st.session_state.setdefault("reference_turns", [])
turns: list[Turn] = st.session_state.reference_turns

with st.sidebar:
    st.header("Настройки поиска")
    threshold = st.slider("Порог косинусного сходства", 0.0, 1.0, 0.15, 0.01,
                          help="При отсутствии подходящего фрагмента чат предложит поиск в открытом источнике.")
    top_k = st.slider("Максимум фрагментов", 1, 6, 5)
    configured = model_configured()
    with st.expander("Режим ответа"):
        mode = st.radio(
            "Как выбрать фрагменты",
            ("model", "extract") if configured else ("extract",),
            format_func=lambda value: "Модель через API" if value == "model" else "Извлечение из базы без модели",
        )
        if not configured:
            st.caption("Для режима API задайте REFERENCE_MODEL_URL и REFERENCE_MODEL в .env и перезапустите чат.")
    st.caption("Используйте учебные вопросы без персональных данных.")
    if st.button("Очистить диалог", use_container_width=True):
        turns.clear()
        st.rerun()

waiting = bool(turns and turns[-1].stop == "approval_required")
chat, evidence = st.columns([1.5, 1], gap="large")

with chat:
    st.subheader("Справочный чат")
    with st.expander("Семь вопросов для демонстрации", expanded=not turns):
        demo = st.selectbox("Вопрос", QUESTIONS)
        run_demo = st.button("Отправить пример", disabled=waiting)
    user_question = st.chat_input("Спросите о STAR*D", max_chars=500, disabled=waiting)
    if run_demo or user_question:
        turn = Turn(
            demo if run_demo else user_question, threshold=threshold, top_k=top_k, model=mode,
            followup=bool(turns and turns[-1].answer),
        )
        with st.spinner("Выполняется поиск и проверка источников"):
            turn.advance()
        turns.append(turn)
    for index, turn in enumerate(turns):
        with st.chat_message("user"):
            st.text(turn.question)
        with st.chat_message("assistant"):
            if turn.stop:
                st.warning(STOP_MESSAGES[turn.stop])
                result = turn.trace[-1]["result"]
                detail = result.get("detail") if turn.stop.startswith("model_") and isinstance(result, dict) else None
                diagnostic = f" · {detail}" if detail else ""
                st.caption(f"Шаг {turn.stop_step} · {turn.stopped_by} · {turn.stop}{diagnostic}")
                if turn.stop == "approval_required":
                    st.caption("В запрос уйдёт только заранее заданная тема поиска. Текст сообщения остаётся в чате.")
                    yes, no = st.columns(2)
                    approved = yes.button("Разрешить поиск", key=f"yes-{index}")
                    rejected = no.button("Отклонить", key=f"no-{index}")
                    if approved or rejected:
                        with st.spinner("Проверяется открытый источник"):
                            turn.advance(decision=approved)
                        st.rerun()
            elif turn.answer:
                st.text(turn.answer)
                if turn.table:
                    row = turn.table
                    st.table([{"Код": row["code"], "Статус": row["status"],
                               "Фаза": row["phase"], "Численность в реестре": row["enrollment"]}])

with evidence:
    st.subheader("Фрагменты и трасса")
    if not turns:
        st.caption("Выберите пример или задайте вопрос, чтобы увидеть результаты поиска.")
    else:
        selected = st.selectbox("Оборот диалога", range(len(turns) - 1, -1, -1),
                                format_func=lambda i: f"{i + 1} · {turns[i].question[:75]}")
        turn = turns[selected]
        fragments_tab, trace_tab = st.tabs(["Найденные фрагменты", "JSONL"])
        with fragments_tab:
            if not turn.found:
                st.caption("Фрагменты не найдены.")
            for fragment in turn.found:
                status = " · архив" if fragment["superseded"] else ""
                with st.expander(f"{fragment['id']} · {fragment['version']}{status}"):
                    score = "" if fragment["score"] is None else f" · сходство {fragment['score']:.3f}"
                    st.caption(f"{fragment['origin']}{score}")
                    st.text(fragment["text"])
                    st.link_button(fragment["source"], fragment["url"])
        with trace_tab:
            st.code(turn.jsonl(), language="json")
            st.download_button("Скачать JSONL", turn.jsonl(), f"trace-{selected + 1}.jsonl",
                               mime="application/x-ndjson")
