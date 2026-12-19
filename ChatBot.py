import re
import sqlite3
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
import sys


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
            self.connection.execute(
                "INSERT INTO training(question, answer, keywords, source, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (question.strip(), answer.strip(), keywords, source, now),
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

    def find_answer(self, query):
        query = query.strip()
        if not query:
            return None

        query_tokens = set(self.tokenize(query))
        with self.lock:
            rows = self.connection.execute(
                "SELECT id, question, answer FROM training"
            ).fetchall()

        best_match = None
        best_score = 0.0
        for row_id, question, answer in rows:
            question_tokens = set(self.tokenize(question))
            overlap = len(query_tokens & question_tokens)
            union = len(query_tokens | question_tokens)
            token_score = overlap / union if union else 0.0
            similarity = SequenceMatcher(
                None, self.normalize(query), self.normalize(question)
            ).ratio()
            substring_score = (
                1.0
                if query.lower() in question.lower()
                or question.lower() in query.lower()
                else 0.0
            )
            score = max(similarity, token_score, substring_score)
            if score > best_score:
                best_score = score
                best_match = (row_id, question, answer)

        if best_score >= 0.35:
            return best_match
        return None

    def training_count(self):
        with self.lock:
            row = self.connection.execute("SELECT COUNT(*) FROM training").fetchone()
        return row[0]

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

    def respond(self, user_text, source="text"):
        text = user_text.strip()
        if not text:
            return "Please say or type something."

        lowered = text.lower()
        if lowered in {"/status", "status"}:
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
                "Ask me naturally, or use /status."
            )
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
        elif lowered in {"clear", "/clear"}:
            self.pending_question = None
            bot_text = "I cleared the current learning step."
        else:
            match = self.database.find_answer(text)
            if match:
                _, question, answer = match
                bot_text = f"{answer}\n\nMatched: {question}"
            elif self.pending_question:
                answer = text
                question = self.pending_question
                self.database.add_training(question, answer, source)
                self.pending_question = None
                bot_text = "Thank you. I saved that answer and will use it next time."
            else:
                bot_text = (
                    "I do not have a saved answer for that yet. "
                    "Teach me with: teach: question | answer"
                )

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
        tk.Button(input_frame, text="Speak", command=self.start_voice).pack(
            side=tk.LEFT, padx=(6, 0)
        )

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

    def start_voice(self):
        if self.listening:
            return
        self.listening = True
        thread = threading.Thread(target=self._listen, daemon=True)
        thread.start()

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
            return

        try:
            recognizer = sr.Recognizer()
            with sr.Microphone() as microphone:
                recognizer.adjust_for_ambient_noise(microphone, duration=0.8)
                self.root.after(0, lambda: self._append("System", "Listening..."))
                audio = recognizer.listen(microphone, phrase_time_limit=12)
            text = recognizer.recognize_google(audio)
            self.root.after(0, lambda: self._handle_voice(text))
        except Exception as error:
            self.root.after(
                0,
                lambda: messagebox.showerror(
                    "Voice error",
                    f"Could not recognize speech: {error}",
                ),
            )
        finally:
            self.listening = False

    def _handle_voice(self, text):
        self._append("You (voice)", text)
        response = self.bot.respond(text, source="voice")
        self._append("Bot", response)

    def on_close(self):
        self.database.close()
        self.root.destroy()


def main():
    root = tk.Tk()
    ChatBotWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()