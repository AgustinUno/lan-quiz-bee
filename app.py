from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO, emit
import time
import csv
import os
import json
from threading import Timer  # Used for a more robust timer management

app = Flask(__name__)
# IMPORTANT: Change this for production!
app.config["SECRET_KEY"] = "PRODUCTION_SECRET_KEY_CHANGE_ME"
socketio = SocketIO(app, async_mode="threading")

# GLOBAL STATE
clients = {}
current_question = None
player_answers = {}
question_start_time = None
QUIZ_TITLE = "Professional Quiz Bee"
# FIX: Use a dictionary to track active timer threads for reliable stopping
active_timers = {}

CSV_FILE = "quiz_questions.csv"

# --- Utility Functions ---

quiz_questions = []
# FIX: Centralize answer processing and alt_answer generation for consistency


def process_question_data(row):
    # Ensure answers is a list of strings
    if isinstance(row["answers"], str):
        answers = [a.strip() for a in row["answers"].split("|") if a.strip()]
    else:
        answers = [a.strip() for a in row["answers"] if a.strip()]

    # All primary answers are considered alternative answers (lowercase for check)
    alt_answers = [a.lower() for a in answers]

    # Add explicit alt_answers from CSV (lowercase for check)
    alt_answers_input = row.get("alt_answers", "")
    if isinstance(alt_answers_input, str):
        alt_answers_from_csv = [a.strip().lower()
                                for a in alt_answers_input.split("|") if a.strip()]
    else:
        alt_answers_from_csv = [a.strip().lower()
                                for a in alt_answers_input if a.strip()]

    alt_answers.extend(alt_answers_from_csv)
    # Remove duplicates from alt_answers
    alt_answers = list(set(alt_answers))

    options_data = row.get("options")
    options_obj = None
    if options_data:
        try:
            if isinstance(options_data, str):
                options_obj = json.loads(options_data)
            elif isinstance(options_data, dict):
                options_obj = options_data
        except json.JSONDecodeError:
            options_obj = None

    # Enforce basic type and range validation
    try:
        time_limit = int(row.get("time_limit", 30))
        points = int(row.get("points", 10))
    except ValueError:
        time_limit = 30
        points = 10

    return {
        "question": row["question"],
        "answers": answers,
        "alt_answers": alt_answers,
        "time_limit": max(10, time_limit),  # Min 10s
        "category": row.get("category", "General"),
        "points": max(1, points),  # Min 1 point
        "type": row.get("type", "text"),
        "options": options_obj
    }


# Initial load from CSV
if os.path.exists(CSV_FILE):
    with open(CSV_FILE, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            # Prepare row for processing (answers/alt_answers might be pipe-separated strings)
            quiz_questions.append(process_question_data(row))


def save_questions_to_csv():
    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        fieldnames = ["question", "answers", "alt_answers",
                      "time_limit", "category", "points", "type", "options"]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for q in quiz_questions:
            options_str = json.dumps(
                q.get("options")) if q.get("options") else ""

            # Only write primary answers back to the main answers column
            writer.writerow({
                "question": q["question"],
                "answers": "|".join(q["answers"]),
                # Filter out primary answers from alt_answers for CSV storage clarity
                "alt_answers": "|".join([a for a in q.get("alt_answers", []) if a not in [pa.lower() for pa in q["answers"]]]),
                "time_limit": q["time_limit"],
                "category": q["category"],
                "points": q["points"],
                "type": q.get("type", "text"),
                "options": options_str
            })


def get_scoreboard_data():
    players = [
        {"sid": sid, "name": c["name"], "score": c["score"],
            "history": c.get("history", [])}
        for sid, c in clients.items() if c["role"] == "player"
    ]
    # FIX: Sort by score (desc), then name (asc) for tie-breaking
    players.sort(key=lambda p: (-p["score"], p["name"]))
    return players
# --- End Utility Functions ---


# --- FLASK ROUTES ---
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/master")
def master():
    return render_template("master.html", questions=quiz_questions, players=get_scoreboard_data(), quiz_title=QUIZ_TITLE)


@app.route("/player")
def player():
    return render_template("player.html", quiz_title=QUIZ_TITLE)


@app.route("/scoreboard")
def scoreboard():
    players = get_scoreboard_data()
    return render_template("scoreboard.html", clients=players, quiz_title=QUIZ_TITLE)

# API Routes (Title/Question Management)


@app.route("/api/title", methods=["GET"])
def get_title_api():
    return jsonify({"title": QUIZ_TITLE})


@app.route("/api/title", methods=["POST"])
def update_title_api():
    global QUIZ_TITLE
    data = request.get_json()
    new_title = data.get("title", "").strip()
    if new_title:
        QUIZ_TITLE = new_title
        socketio.emit("title_update", {"title": QUIZ_TITLE}, namespace="/")
        return jsonify({"success": True, "title": QUIZ_TITLE})
    return jsonify({"success": False, "msg": "Title cannot be empty."})


@app.route("/api/question", methods=["POST"])
def add_or_update_question():
    data = request.get_json()
    idx = data.get("index")

    # Basic validation for required fields
    if not all(k in data for k in ["question", "answers", "time_limit", "points", "category"]):
        return jsonify({"success": False, "msg": "Missing required fields."}), 400

    # Process and validate question data using the utility function
    try:
        # Structure data similarly to a row, ensuring answers/alt_answers are lists or strings
        question = process_question_data({
            "question": data["question"],
            "answers": data["answers"],
            "alt_answers": data.get("alt_answers", []),
            "time_limit": str(data["time_limit"]),
            "category": data["category"],
            "points": str(data["points"]),
            "type": data.get("type", "text"),
            "options": data.get("options")
        })

    except Exception as e:
        return jsonify({"success": False, "msg": f"Invalid data format: {e}"}), 400

    if idx is not None:
        if 0 <= idx < len(quiz_questions):
            quiz_questions[idx] = question
        else:
            return jsonify({"success": False, "msg": "Question index out of bounds."}), 400
    else:
        quiz_questions.append(question)

    save_questions_to_csv()

    socketio.emit("master_data_change", namespace="/master")

    return jsonify({"success": True, "questions": quiz_questions})


@app.route("/api/question/<int:idx>", methods=["DELETE"])
def delete_question_api(idx):
    if 0 <= idx < len(quiz_questions):
        quiz_questions.pop(idx)
        save_questions_to_csv()

        # Notify Master pages that question data has changed
        socketio.emit("master_data_change", namespace="/master")

    return jsonify({"success": True, "questions": quiz_questions})


def has_master():
    return any(c["role"] == "master" for c in clients.values())


# --- SOCKET.IO LOGIC ---
@socketio.on("join_master")
def join_master(data):
    sid = request.sid
    # FIX: Add a check for an active question to prevent joining during a game
    if has_master() or current_question is not None:
        msg = "A quiz master already exists." if has_master(
        ) else "Cannot join, a question is currently active."
        socketio.emit("error_message", {"msg": msg}, room=sid)
        return
    clients[sid] = {"name": data["name"], "role": "master", "score": 0}
    emit("master_joined", {"name": data["name"]}, broadcast=True)


@socketio.on("join_player")
def join_player(data):
    clients[request.sid] = {"name": data["name"],
                            "role": "player", "score": 0, "history": []}
    emit("player_joined", {"name": data["name"]}, broadcast=True)
    # Scoreboard update on join is acceptable and required for initial view setup


@socketio.on("send_question")
def send_question(data):
    sid = request.sid
    if sid not in clients or clients[sid]["role"] != "master":
        return

    global current_question, player_answers, question_start_time
    if current_question is not None:
        socketio.emit("error_message", {
                      "msg": "A question is already active."}, room=sid)
        return

    # FIX: Question numbering must be based on player history length (most questions played)
    current_q_num = 0
    for c in clients.values():
        if c["role"] == "player":
            current_q_num = max(current_q_num, len(c.get("history", [])))
    current_q_num += 1

    current_question = data
    current_question["q_num"] = current_q_num

    player_answers = {}
    question_start_time = time.time()

    question_to_send = {k: v for k, v in current_question.items() if k not in [
        'answers', 'alt_answers']}

    socketio.emit("new_question", question_to_send, namespace="/")

    # FIX: Use a named timer for tracking and reliable cancellation
    timer = Timer(current_question["time_limit"], question_end_logic, args=[
                  current_question["time_limit"]])
    active_timers["question_timer"] = timer
    timer.start()


@socketio.on("submit_answer")
def submit_answer(data):
    sid = request.sid
    if sid not in clients or clients[sid]["role"] != "player":
        return
    if current_question is None:
        emit("error_message", {"msg": "No active question."}, room=sid)
        return

    global player_answers
    if sid in player_answers:
        emit("error_message", {
             "msg": "You have already submitted an answer."}, room=sid)
        return

    raw_answer = data["answer"].strip()
    processed_answer = raw_answer.lower()
    correct_answers = current_question["alt_answers"]

    is_correct = processed_answer in correct_answers
    answer_time = time.time()
    time_taken = round(answer_time - question_start_time, 3)

    # FIX: Store raw answer for display on master side
    player_answers[sid] = {"answer": raw_answer,
                           "correct": is_correct, "time_taken": time_taken}

    points_awarded = 0
    if is_correct:
        points_awarded = current_question.get("points", 1)
        # Score is added at submission, but final history is written at question end
        clients[sid]["score"] += points_awarded

    # Temporary history entry for "submitted" status, final is written in question_end_logic
    clients[sid]["history"].append({
        "q_num": current_question["q_num"],
        "correct": is_correct,
        "points": points_awarded,
        "submitted_answer": raw_answer,
        "submitted": True  # Crucial flag for master/player side tracking
    })

    # 1. Master tracking: Only Master sees the submission event.
    socketio.emit("answer_result", {
        "sid": sid,
        "name": clients[sid]["name"],
        "answer": raw_answer,
        "time_taken": time_taken,
        "score_delta": points_awarded  # FIX: Send points delta for master to display
    }, namespace="/master")

    # 2. Player confirmation: Only the submitting player sees this.
    socketio.emit("answer_result", {
        "time_taken": time_taken,
        # FIX: Send q_num to player for history update
        "q_num": current_question["q_num"]
    }, room=sid)


@socketio.on("force_stop_question")
def force_stop_question():
    sid = request.sid
    if sid not in clients or clients[sid]["role"] != "master":
        return

    global current_question
    if current_question:
        # FIX: Cancel the active timer immediately
        timer = active_timers.pop("question_timer", None)
        if timer:
            timer.cancel()

        # Run end logic as if time ran out
        seconds_elapsed = round(time.time() - question_start_time, 3)
        question_end_logic(seconds_elapsed)


def question_end_logic(seconds_elapsed):
    global current_question

    if current_question is None:
        return

    q_num_ended = current_question["q_num"]

    # 1. Update history for ALL players (responders and non-responders)
    for sid, info in list(clients.items()):
        if info["role"] == "player":

            # Find the history item for the current question number
            history_index = -1
            for i, h in enumerate(info["history"]):
                if h["q_num"] == q_num_ended:
                    history_index = i
                    break

            # Case 2: Player did NOT submit (No history item with this q_num)
            if history_index == -1:
                info["history"].append({
                    "q_num": q_num_ended,
                    "correct": False,
                    "points": 0,
                    "submitted_answer": "— NO ANSWER —",
                    "submitted": False
                })
                # Add a dummy answer entry for internal tracking
                player_answers[sid] = {
                    "answer": "— NO ANSWER —", "correct": False, "time_taken": seconds_elapsed}

            # Case 1: Player submitted (History already exists from submit_answer)
            # The history item is already complete.

    # Send end signal before the countdown
    socketio.emit("question_ended", {"q_num": q_num_ended}, namespace="/")
    # FIX: Send explicit end signal to master
    socketio.emit("question_ended", {
                  "q_num": q_num_ended}, namespace="/master")

    # 2. Start Scoreboard Reveal Countdown (Only for scoreboard clients)
    REVEAL_COUNTDOWN = 3
    for i in range(REVEAL_COUNTDOWN, 0, -1):
        socketio.emit("reveal_countdown", {"time": i}, namespace="/scoreboard")
        socketio.sleep(1)

    # 3. Final Scoreboard Update (After countdown)
    socketboard_data = get_scoreboard_data()
    # FIX: Send to master as well for final score update
    socketio.emit("scoreboard_update", socketboard_data, namespace="/master")
    socketio.emit("scoreboard_update", socketboard_data,
                  namespace="/scoreboard")

    # 4. Correct Answer Reveal
    correct_answers = current_question["answers"]

    reveal_data = {
        "q_num": q_num_ended,
        "correct_answers": correct_answers,
        "points": current_question["points"],
        "type": current_question["type"],
        # Ensure options is a string for JSON transport
        "options": json.dumps(current_question.get("options"))
    }
    socketio.emit("correct_answer_reveal", reveal_data, namespace="/")

    # Final cleanup
    current_question = None
    # Remove timer reference after it's done
    active_timers.pop("question_timer", None)


@socketio.on("disconnect")
def handle_disconnect():
    sid = request.sid

    if sid in clients:
        role = clients[sid]["role"]
        clients.pop(sid, None)
        player_answers.pop(sid, None)

        if role == "master":
            # FIX: If the Master disconnects, cancel any running timer to prevent ghost question_end_logic calls
            timer = active_timers.pop("question_timer", None)
            if timer:
                timer.cancel()

            # FIX: Emit master disconnected event
            socketio.emit("master_disconnected", namespace="/")

        # Update scoreboard for player joins/leaves
        socketio.emit("scoreboard_update", get_scoreboard_data(),
                      namespace="/scoreboard")


if __name__ == "__main__":
    # FIX: Use debug=True in local development
    socketio.run(app, host="0.0.0.0", port=5000, debug=True)
