
import sqlite3
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
import sys
import json
import re
from urllib.parse import quote_plus
from urllib.request import Request, urlopen


if getattr(sys, "frozen", False):
    BASE_DIR = str(Path(sys.executable).resolve().parent)
else:
    BASE_DIR = str(Path(__file__).resolve().parent)
DATABASE_PATH = str(Path(BASE_DIR) / "voice_database.db")


class VoiceDatabase:
    def __init__(self, path=None):
        self.path = path or DATABASE_PATH
        self.connection = sqlite3.connect(self.path, check_same_thread=False)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS training (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                keywords TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'text',
                created_at TEXT NOT NULL
            )
            """
        )
        training_columns = {
            row[1]
            for row in self.connection.execute("PRAGMA table_info(training)").fetchall()
        }
        if "source" not in training_columns:
            self.connection.execute(
                "ALTER TABLE training ADD COLUMN source TEXT NOT NULL DEFAULT 'text'"
            )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_text TEXT NOT NULL,
                bot_text TEXT NOT NULL,
                source TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_training_question ON training(question)"
        )
        self.connection.commit()
        self.lock = threading.Lock()

    def close(self):
        with self.lock:
            self.connection.close()

    def add_training(self, question, answer, source="text"):
        now = datetime.now().isoformat(timespec="seconds")
        keywords = " ".join(sorted(self.tokenize(question)))
        with self.lock:
            question = question.strip()
            answer = answer.strip()
            existing = None
            normalized_question = self.normalize(question)
            for row in self.connection.execute(
                "SELECT id, question FROM training"
            ).fetchall():
                if self.normalize(row[1]) == normalized_question:
                    existing = row[0]
                    break

            if existing is not None:
                self.connection.execute(
                    "UPDATE training "
                    "SET answer = ?, keywords = ?, source = ?, created_at = ? "
                    "WHERE id = ?",
                    (answer, keywords, source, now, existing),
                )
            else:
                self.connection.execute(
                    "INSERT INTO training(question, answer, keywords, source, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (question, answer, keywords, source, now),
                )
            self.connection.commit()

    def add_conversation(self, user_text, bot_text, source="text"):
        now = datetime.now().isoformat(timespec="seconds")
        with self.lock:
            self.connection.execute(
                "INSERT INTO conversations(user_text, bot_text, source, created_at) VALUES (?, ?, ?, ?)",
                (user_text.strip(), bot_text.strip(), source, now),
            )
            self.connection.commit()

    def clear_conversations(self):
        with self.lock:
            self.connection.execute("DELETE FROM conversations")
            self.connection.commit()

    def find_answer(self, query):
        query = query.strip()
        if not query:
            return None

        normalized_query = self.normalize(query)
        query_tokens = set(self.tokenize(query))
        if not query_tokens:
            return None

        with self.lock:
            rows = self.connection.execute(
                "SELECT id, question, answer FROM training"
            ).fetchall()

        best_match = None
        best_score = 0.0
        for row_id, question, answer in rows:
            normalized_question = self.normalize(question)
            if normalized_query == normalized_question:
                return (row_id, question, answer)

            question_tokens = set(self.tokenize(question))
            if not question_tokens:
                continue

            missing_query_tokens = query_tokens - question_tokens
            missing_question_tokens = question_tokens - query_tokens

            if missing_query_tokens or missing_question_tokens:
                continue

            similarity = SequenceMatcher(
                None, normalized_query, normalized_question
            ).ratio()
            score = similarity
            if score > best_score:
                best_score = score
                best_match = (row_id, question, answer)

        if best_score >= 0.88:
            return best_match
        return None

    def training_count(self):
        with self.lock:
            row = self.connection.execute("SELECT COUNT(*) FROM training").fetchone()
        return row[0]

    def status(self):
        with self.lock:
            training_count = self.connection.execute(
                "SELECT COUNT(*) FROM training"
            ).fetchone()[0]
            conversation_count = self.connection.execute(
                "SELECT COUNT(*) FROM conversations"
            ).fetchone()[0]
        return training_count, conversation_count, self.path

    @staticmethod
    def normalize(text):
        text = re.sub(r"[^\w\s]", " ", text.lower())
        return re.sub(r"\s+", " ", text).strip()

    @classmethod
    def tokenize(cls, text):
        stop_words = {
            "a", "an", "and", "are", "can", "did", "do", "does", "for", "from",
            "how", "i", "is", "it", "me", "of", "on", "please", "tell", "the",
            "to", "what", "when", "where", "which", "who", "why", "with",
        }
        words = cls.normalize(text).split()
        return [word for word in words if len(word) > 1 and word not in stop_words]


class LocalChatBot:
    def __init__(self, database):
        self.database = database
        self.pending_question = None
        self.pending_answer = None
        self.overwrite_mode = False
        self.overwrite_question = None
        self.awaiting_overwrite_question = False
        self.correction_mode = False
        self.correction_question = None
        self.last_answer_question = None
        self.last_answer_text = None
        self.last_candidate = None
        self.last_web_query = None
        self.google_mode = False
        self.database_mode = False

    def search_internet(self, query, max_results=3):
        query = query.strip()
        if not query:
            return "Please enter something to search."

        try:
            instant_url = (
                "https://api.duckduckgo.com/?"
                + "q=" + quote_plus(query)
                + "&format=json&no_html=1&skip_disambig=1"
            )
            request = Request(
                instant_url,
                headers={"User-Agent": "Mozilla/5.0 LocalVoiceChatBot"},
            )
            with urlopen(request, timeout=8) as response:
                data = json.loads(response.read().decode("utf-8"))

            if data.get("AbstractText"):
                source = data.get("AbstractURL") or data.get("Heading") or "DuckDuckGo"
                return (
                    f"{data['AbstractText']}\n\n"
                    f"Source: {source}"
                )

            google_url = "https://www.google.com/search?q=" + quote_plus(query)
            request = Request(
                google_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            with urlopen(request, timeout=8) as response:
                html = response.read().decode("utf-8", errors="ignore")

            titles = re.findall(r"<h3[^>]*>(.*?)</h3>", html, re.IGNORECASE | re.DOTALL)
            cleaned_titles = []
            for title in titles:
                title = re.sub(r"<[^>]+>", "", title)
                title = re.sub(r"\s+", " ", title).strip()
                if title:
                    cleaned_titles.append(title)
                if len(cleaned_titles) >= max_results:
                    break

            if cleaned_titles:
                results = "\n".join(
                    f"{index}. {title}"
                    for index, title in enumerate(cleaned_titles, start=1)
                )
                return (
                    f"I found these Google results:\n{results}\n\n"
                    f"Search: {google_url}"
                )
        except Exception as error:
            return f"Internet search failed: {error}"

        return f"No direct answer was found. Google search: https://www.google.com/search?q={quote_plus(query)}"

    def search_google(self, query, max_results=3):
        query = query.strip()
        if not query:
            return "Please enter a Google search question."

        try:
            google_url = "https://www.google.com/search?q=" + quote_plus(query)
            request = Request(
                google_url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 Chrome/131 Safari/537.36"
                    )
                },
            )
            with urlopen(request, timeout=10) as response:
                html = response.read().decode("utf-8", errors="ignore")

            title_matches = re.findall(
                r"<h3[^>]*>(.*?)</h3>",
                html,
                re.IGNORECASE | re.DOTALL,
            )
            titles = []
            for title in title_matches:
                title = re.sub(r"<[^>]+>", "", title)
                title = re.sub(r"\s+", " ", title).strip()
                if title and title not in titles:
                    titles.append(title)
                if len(titles) >= max_results:
                    break

            if titles:
                results = "\n".join(
                    f"{index}. {title}"
                    for index, title in enumerate(titles, start=1)
                )
                return (
                    f"Google search answer for '{query}':\n"
                    f"{results}\n\n"
                    f"Source: {google_url}"
                )
        except Exception as error:
            google_error = str(error)
        else:
            google_error = ""

        fallback = self.search_internet(query, max_results)
        if "Internet search failed:" not in fallback:
            return fallback
        if google_error:
            return f"Google connection failed: {google_error}"
        return f"No Google answer was found. Search: https://www.google.com/search?q={quote_plus(query)}"

    def respond(self, user_text, source="text"):
        text = user_text.strip()
        if not text:
            return "Please say or type something."

        lowered = text.lower()
        lowered = re.sub(r"[\s]+", " ", lowered).strip()
        lowered = re.sub(r"^\s*(please\s+)?", "", lowered)

        google_database_variants = (
            "connect to google database",
            "connect google database",
            "google database",
        )
        if (
            lowered in google_database_variants
            or "connect to google database connect to google" in lowered
        ):
            text = "connect to google"
            lowered = "connect to google"

        if (
            "connect to voice database" in lowered
            or "connect voice database" in lowered
            or "connect to voice data" in lowered
            or "connect to local data" in lowered
            or "connect to local database" in lowered
        ):
            text = "connect to voice database"
            lowered = "connect to voice database"
        save_commands = {
            "please save it",
            "save it",
            "save this",
            "please save this",
            "save the answer",
            "please save the answer",
        }
        clear_commands = {
            "clear",
            "/clear",
            "clear history",
            "clear chat",
            "clear the history",
            "clear the chat",
            "clear screen",
        }
        if lowered in save_commands:
            if (
                self.correction_mode
                and self.correction_question
                and self.pending_answer
            ):
                self.database.add_training(
                    self.correction_question,
                    self.pending_answer,
                    source,
                )
                bot_text = "Corrected answer saved. The previous answer was replaced."
                self.correction_mode = False
                self.correction_question = None
                self.pending_answer = None
            elif self.overwrite_mode and self.overwrite_question and self.pending_answer:
                self.database.add_training(
                    self.overwrite_question,
                    self.pending_answer,
                    source,
                )
                bot_text = "Overwrite saved. The previous answer was replaced."
                self.overwrite_mode = False
                self.overwrite_question = None
                self.awaiting_overwrite_question = False
                self.pending_question = None
                self.pending_answer = None
            elif self.pending_question and self.pending_answer:
                self.database.add_training(
                    self.pending_question,
                    self.pending_answer,
                    source,
                )
                bot_text = "Saved. I updated or added the answer in the voice database."
                self.pending_question = None
                self.pending_answer = None
            elif self.last_web_query and self.last_candidate:
                self.database.add_training(
                    self.last_web_query,
                    self.last_candidate,
                    source,
                )
                bot_text = "Saved the internet answer to the voice database."
                self.last_candidate = None
                self.last_web_query = None
            elif self.last_candidate:
                self.database.add_training(
                    "remember",
                    self.last_candidate,
                    source,
                )
                bot_text = "Saved the latest result to the voice database."
                self.last_candidate = None
            else:
                bot_text = "There is no recent result to save."
        elif lowered in {
            "connect to voice database",
            "connect voice database",
            "open voice database",
            "start voice database",
            "connect to database",
            "connect to voice data",
            "connect voice data",
            "connect to local database",
            "connect local database",
            "connect to local data",
            "connect local data",
        }:
            try:
                training_count, conversation_count, database_path = (
                    self.database.status()
                )
                self.database_mode = True
                self.google_mode = False
                bot_text = (
                    "Connected to the local voice database.\n"
                    f"Training answers: {training_count}\n"
                    f"Conversation records: {conversation_count}\n"
                    f"Database: {database_path}"
                )
            except Exception as error:
                self.database_mode = False
                bot_text = f"Could not connect to the voice database: {error}"
        elif lowered in {
            "disconnect voice database",
            "close voice database",
            "stop voice database",
            "disconnect database",
        }:
            self.database_mode = False
            bot_text = "Voice database mode stopped."
        elif (
            lowered in {
                "connect to google",
                "connect google",
                "open google",
                "start google",
            }
        ):
            self.google_mode = True
            bot_text = "Connected to Google search. What should I search?"
        elif lowered in {
            "disconnect google",
            "close google",
            "stop google search",
        }:
            self.google_mode = False
            bot_text = "Google search mode stopped."
        elif (
            lowered.startswith("connect to google ")
            or lowered.startswith("connect google ")
            or lowered.startswith("google search ")
        ):
            if lowered.startswith("connect to google and search "):
                query = text[len("connect to google and search "):].strip()
            elif lowered.startswith("connect google and search "):
                query = text[len("connect google and search "):].strip()
            elif lowered.startswith("connect to google "):
                query = text[len("connect to google "):].strip()
            elif lowered.startswith("connect google "):
                query = text[len("connect google "):].strip()
            elif lowered.startswith("google search "):
                query = text[len("google search "):].strip()
            else:
                query = text.strip()
            self.google_mode = True
            bot_text = self.search_google(query)
            self.last_candidate = bot_text
            self.last_web_query = query
        elif self.google_mode and not (
            lowered.startswith("google ")
            or lowered.startswith("search ")
            or lowered.startswith("search for ")
            or lowered.startswith("look up ")
        ):
            bot_text = self.search_google(text)
            self.last_candidate = bot_text
            self.last_web_query = text
        elif (
            lowered in {
                "the answer is wrong",
                "that answer is wrong",
                "answer is wrong",
                "change the answer",
                "change answer",
                "correct the answer",
                "change to correct answer",
            }
            or lowered.startswith("change the answer to ")
            or lowered.startswith("change answer to ")
            or lowered.startswith("correct the answer to ")
        ):
            if lowered.startswith("change the answer to "):
                proposed_answer = text[len("change the answer to "):].strip()
            elif lowered.startswith("change answer to "):
                proposed_answer = text[len("change answer to "):].strip()
            elif lowered.startswith("correct the answer to "):
                proposed_answer = text[len("correct the answer to "):].strip()
            else:
                proposed_answer = ""

            question = self.last_answer_question
            if not question:
                bot_text = "Which previous question do you want to correct?"
                self.correction_mode = True
                self.correction_question = None
                self.pending_answer = proposed_answer or None
            elif proposed_answer:
                self.correction_mode = True
                self.correction_question = question
                self.pending_answer = proposed_answer
                bot_text = (
                    f"Corrected answer received for '{question}'. "
                    "Say 'save it' to replace the wrong answer."
                )
            else:
                self.correction_mode = True
                self.correction_question = question
                self.pending_answer = None
                bot_text = "What is the correct answer?"
        elif self.correction_mode and self.correction_question is None:
            match = self.database.find_answer(text)
            if not match:
                bot_text = "I could not find that saved question."
                self.correction_mode = False
            else:
                _, saved_question, old_answer = match
                self.correction_question = saved_question
                self.last_answer_question = saved_question
                self.pending_answer = None
                bot_text = (
                    f"What is the correct answer for '{saved_question}'?"
                    f"\n\nCurrent answer: {old_answer}"
                )
        elif self.correction_mode and self.correction_question and not self.pending_answer:
            self.pending_answer = text
            bot_text = (
                "Correct answer received. Say 'save it' to replace "
                "the wrong answer."
            )
        elif self.awaiting_overwrite_question:
            match = self.database.find_answer(text)
            if not match:
                bot_text = "I could not find that saved question."
                self.awaiting_overwrite_question = False
            else:
                _, saved_question, old_answer = match
                self.awaiting_overwrite_question = False
                self.overwrite_mode = True
                self.overwrite_question = saved_question
                self.pending_answer = None
                bot_text = (
                    f"Which new answer should replace this answer for "
                    f'"{saved_question}"?\n\nPrevious answer: {old_answer}'
                )
        elif (
            lowered == "overwrite"
            or lowered == "overwrite answer"
            or lowered == "overwrite the answer"
            or lowered.startswith("overwrite the answer ")
            or lowered.startswith("overwrite answer ")
            or lowered.startswith("overwrite ")
        ):
            question = text
            for prefix in (
                "overwrite the answer of ",
                "overwrite the answer for ",
                "overwrite the answer to ",
                "overwrite the answer ",
                "overwrite answer ",
                "overwrite ",
            ):
                if question.lower().startswith(prefix):
                    question = question[len(prefix):].strip()
                    break

            if VoiceDatabase.normalize(question) in {
                "overwrite",
                "overwrite answer",
                "overwrite the answer",
            }:
                question = ""

            if not question:
                self.awaiting_overwrite_question = True
                bot_text = "Which question should I overwrite?"
            else:
                match = self.database.find_answer(question)
                if not match:
                    bot_text = "I could not find that saved question."
                else:
                    _, saved_question, old_answer = match
                    self.overwrite_mode = True
                    self.overwrite_question = saved_question
                    self.pending_answer = None
                    bot_text = (
                        f"Which new answer should replace this answer for "
                        f'"{saved_question}"?\n\nPrevious answer: {old_answer}'
                    )
        elif self.overwrite_mode and not self.pending_answer:
            self.pending_answer = text
            bot_text = (
                "New answer received. Say 'save it' to overwrite "
                "the previous answer."
            )
        elif lowered in {
            "/status",
            "status",
        }:
            count = self.database.training_count()
            bot_text = (
                f"I have {count} saved training item"
                f"{'s' if count != 1 else ''}."
            )
        elif lowered in {"help", "/help"} or lowered in {
            "how can i teach you",
            "how do i teach you",
            "how to teach you",
            "teach me how to teach you",
            "what can i teach you",
        }:
            bot_text = (
                "Teach me with: teach: question | answer\n"
                "You can also say: learn: question | answer\n"
                "Or say: remember that <information>\n"
                "Say 'please save it' to save the latest answer.\n"
                "Say 'search for <topic>' or 'google <topic>' for internet search.\n"
                "Say 'connect to Google' to search Google continuously.\n"
                "Say 'connect to voice database' to connect the local database.\n"
                "Ask me naturally, or use /status."
            )
        elif (
            lowered.startswith("search ")
            or lowered.startswith("google ")
            or lowered.startswith("search for ")
            or lowered.startswith("look up ")
        ):
            if lowered.startswith("search for "):
                query = text[len("search for "):].strip()
            elif lowered.startswith("search "):
                query = text[len("search "):].strip()
            elif lowered.startswith("google "):
                query = text[len("google "):].strip()
            else:
                query = text[len("look up "):].strip()
            bot_text = self.search_google(query)
            self.last_candidate = bot_text
            self.last_web_query = query
        elif (
            lowered.startswith("teach:")
            or lowered.startswith("teach ")
            or lowered.startswith("learn:")
            or lowered.startswith("learn ")
            or lowered.startswith("remember:")
        ):
            bot_text = self._teach(text, source)
        elif lowered.startswith("remember that "):
            answer = text[len("remember that "):].strip()
            if answer:
                self.database.add_training("remember", answer, source)
                bot_text = "Saved to the voice database. I will remember that information."
            else:
                bot_text = "What information should I remember?"
        elif lowered.startswith("save that "):
            answer = text[len("save that "):].strip()
            if answer:
                self.database.add_training("save", answer, source)
                bot_text = "Saved to the voice database."
            else:
                bot_text = "What should I save?"
        elif lowered in clear_commands:
            self.pending_question = None
            self.pending_answer = None
            self.last_candidate = None
            self.last_web_query = None
            self.overwrite_mode = False
            self.overwrite_question = None
            self.awaiting_overwrite_question = False
            self.database.clear_conversations()
            self.google_mode = False
            self.database_mode = False
            bot_text = "History cleared."
        else:
            match = self.database.find_answer(text)
            if match:
                _, question, answer = match
                self.last_answer_question = question
                self.last_answer_text = answer
                bot_text = f"{answer}\n\nMatched: {question}"
            elif self.pending_question:
                self.pending_answer = text
                bot_text = (
                    "I received the answer. "
                    "Say 'please save it' to save it in the voice database."
                )
            else:
                self.pending_question = text
                self.pending_answer = None
                bot_text = (
                    "I could not find an exact match for that question. "
                    "What answer should I give for this question?"
                )

        if lowered not in clear_commands:
            self.database.add_conversation(text, bot_text, source)
        return bot_text

    def _teach(self, text, source="text"):
        if ":" in text:
            payload = text.split(":", 1)[1].strip()
        elif text.lower().startswith("teach "):
            payload = text[len("teach "):].strip()
        elif text.lower().startswith("learn "):
            payload = text[len("learn "):].strip()
        else:
            payload = text.strip()

        payload_lower = payload.lower()
        is_natural_fact = False
        for prefix in ("me that ", "me ", "that "):
            if payload_lower.startswith(prefix):
                if prefix == "me that " or prefix == "that ":
                    is_natural_fact = True
                payload = payload[len(prefix):].strip()
                payload_lower = payload.lower()
                break

        separators = (
            " pipe ",
            " bar ",
            " with the answer ",
            " and the answer is ",
            " answer is ",
        )
        for separator in separators:
            if separator in payload_lower:
                position = payload_lower.find(separator)
                question = payload[:position].strip()
                answer = payload[position + len(separator):].strip()
                if question and answer:
                    payload = f"{question}|{answer}"
                break

        if "|" not in payload:
            if " answer " in payload_lower:
                position = payload_lower.find(" answer ")
                question = payload[:position].strip()
                answer = payload[position + len(" answer "):].strip()
                if question and answer:
                    payload = f"{question}|{answer}"
            elif is_natural_fact and " is " in payload_lower:
                position = payload_lower.find(" is ")
                subject = payload[:position].strip()
                answer = payload[position + len(" is "):].strip()
                if subject and answer:
                    question = f"What is {subject}?"
                    payload = f"{question}|{answer}"

        if "|" not in payload:
            self.pending_question = payload
            self.pending_answer = None
            return "What answer should I give to that question?"

        question, answer = payload.split("|", 1)
        question = question.strip()
        answer = answer.strip()
        if not question or not answer:
            return "Please use this format: teach: question | answer"

        self.database.add_training(question, answer, source)
        return "Training saved to the voice database. I will remember this for next time."


class ChatBotWindow:
    def __init__(self, root):
        self.root = root
        self.database = VoiceDatabase()
        self.bot = LocalChatBot(self.database)
        self.listening = False

        root.title("Local Voice ChatBot")
        root.geometry("760x560")

        self.chat = scrolledtext.ScrolledText(root, wrap=tk.WORD, state="disabled")
        self.chat.pack(fill=tk.BOTH, expand=True, padx=12, pady=(12, 6))

        input_frame = tk.Frame(root)
        input_frame.pack(fill=tk.X, padx=12, pady=(6, 12))

        self.input_box = tk.Entry(input_frame)
        self.input_box.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.input_box.bind("<Return>", lambda event: self.send_text())

        tk.Button(input_frame, text="Send", command=self.send_text).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        self.start_listening_button = tk.Button(
            input_frame, text="Start Listening", command=self.start_voice
        )
        self.start_listening_button.pack(side=tk.LEFT, padx=(6, 0))

        self.stop_listening_button = tk.Button(
            input_frame,
            text="Stop Listening",
            command=self.stop_voice,
            state="disabled",
        )
        self.stop_listening_button.pack(side=tk.LEFT, padx=(6, 0))

        self._append("Bot", "Hello! I am ready. Type help or teach: question | answer.")
        self.input_box.focus_set()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _append(self, speaker, message):
        self.chat.configure(state="normal")
        self.chat.insert(tk.END, f"{speaker}: {message}\n\n")
        self.chat.see(tk.END)
        self.chat.configure(state="disabled")

    def send_text(self):
        user_text = self.input_box.get().strip()
        if not user_text:
            return
        self.input_box.delete(0, tk.END)
        self._append("You", user_text)
        response = self.bot.respond(user_text, source="text")
        self._append("Bot", response)
        if self._is_clear_history_command(user_text):
            self.database.clear_conversations()
            self._clear_chat_screen()

    def _is_clear_history_command(self, text):
        return text.strip().lower() in {
            "clear",
            "/clear",
            "clear history",
            "clear chat",
            "clear the history",
            "clear the chat",
            "clear screen",
        }

    def _clear_chat_screen(self):
        self.chat.configure(state="normal")
        self.chat.delete("1.0", tk.END)
        self.chat.configure(state="disabled")

    def start_voice(self):
        if self.listening:
            return
        self.listening = True
        self.start_listening_button.configure(state="disabled")
        self.stop_listening_button.configure(state="normal")
        self._append("System", "Continuous listening started.")
        thread = threading.Thread(target=self._listen, daemon=True)
        thread.start()

    def stop_voice(self):
        if not self.listening:
            return
        self.listening = False
        self.start_listening_button.configure(state="normal")
        self.stop_listening_button.configure(state="disabled")
        self._append("System", "Listening stopped.")

    def _listen(self):
        try:
            import speech_recognition as sr
            import pyaudio
        except ImportError as error:
            missing_import = getattr(error, "name", str(error))
            self.root.after(
                0,
                lambda: messagebox.showerror(
                    "Voice unavailable",
                    "Required voice packages are missing.\n\n"
                    f"Python: {sys.executable}\n"
                    f"Missing import: {missing_import}\n\n"
                    f"Run:\n\"{sys.executable}\" -m pip install -r "
                    f"{Path(BASE_DIR) / 'requirements.txt'}",
                ),
            )
            self.listening = False
            self.root.after(0, self._reset_listening_buttons)
            return

        try:
            recognizer = sr.Recognizer()
            with sr.Microphone() as microphone:
                recognizer.adjust_for_ambient_noise(microphone, duration=0.8)
                while self.listening:
                    try:
                        audio = recognizer.listen(
                            microphone,
                            timeout=1,
                            phrase_time_limit=12,
                        )
                        text = recognizer.recognize_google(audio)
                        self.root.after(
                            0,
                            lambda recognized=text: self._handle_voice(recognized),
                        )
                    except sr.WaitTimeoutError:
                        continue
                    except sr.UnknownValueError:
                        continue
        except Exception as error:
            error_message = str(error)
            self.root.after(
                0,
                lambda: messagebox.showerror(
                    "Voice error",
                    f"Could not recognize speech: {error_message}",
                ),
            )
        finally:
            self.listening = False
            self.root.after(0, self._reset_listening_buttons)

    def _reset_listening_buttons(self):
        self.listening = False
        self.start_listening_button.configure(state="normal")
        self.stop_listening_button.configure(state="disabled")

    def _handle_voice(self, text):
        self._append("You (voice)", text)
        response = self.bot.respond(text, source="voice")
        self._append("Bot", response)
        if self._is_clear_history_command(text):
            self.database.clear_conversations()
            self._clear_chat_screen()

    def on_close(self):
        self.listening = False
        self.database.close()
        self.root.destroy()


def main():
    root = tk.Tk()
    ChatBotWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()