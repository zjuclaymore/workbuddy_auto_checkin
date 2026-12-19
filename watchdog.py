#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""签到巡检（运行在 GitHub Actions 上，不依赖本机开机，也不消耗 WorkBuddy 积分）。

每天 16:43（北京时间）在各签到的定时任务之后运行一次，检查四项跑在 GitHub 上的签到：
WorkBuddy 签到、嘉立创签到、Haozy 签到、B 站抽奖日报。
  1. 逐个检查今天是否真的成功（WorkBuddy 读取运行日志里的结论，其余看运行结论）；
  2. 今天没有成功记录的，自动补触发一次，并等它跑完；
  3. 仍有失败、没有运行记录或无法确认的才发邮件；全部成功时不发任何邮件。
     正在正常运行的不算异常；微软积分只在本机运行，由本机每日任务自己的失败邮件负责，不在巡检范围内。

环境变量：
  GITHUB_TOKEN     对各仓库有 repo + workflow 权限的 Token（缺失时会发邮件提醒配置）
  SMTP_USER / SMTP_AUTH_CODE   QQ 邮箱账号与 SMTP 授权码
  WATCHDOG_RETRY_MINUTES       等待补触发运行的最长时间（分钟，默认 10）

用法：
  python watchdog.py              正式运行
  python watchdog.py --dry-run    只检查并打印结果，不补触发、不发邮件
  python watchdog.py --test-mail  只发一封测试邮件
"""
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

API = "https://api.github.com"
BJ = timezone(timedelta(hours=8))
RESULT_LINE = re.compile(r"RESULT_JSON (\{.*\})")
RETRY_MINUTES = int(os.environ.get("WATCHDOG_RETRY_MINUTES", "10") or 10)
STALE_HOURS = 2  # 一次运行开始这么久还没结束，视为卡住
RECIPIENT = "2478493290@qq.com"

TARGETS = [
    {"name": "WorkBuddy 签到", "repo": "zjuclaymore/workbuddy_auto_checkin", "workflow": "daily.yml", "verify": "result_json",
     "hint": "若原因是登录凭据失效：云端用的凭据只能由本机同步。请在已登录 WorkBuddy 的电脑上双击 "
             "checkin_hub\\checkin.bat，它会把本机最新登录凭据写入 GitHub Secret 并补签。"},
    {"name": "嘉立创签到", "repo": "zjuclaymore/jlc-signin-actions", "workflow": "signin.yml", "verify": "conclusion",
     "inputs": {"check_only": False}},
    {"name": "Haozy 签到", "repo": "zjuclaymore/haozy-daily-checkin", "workflow": "haozy-checkin.yml", "verify": "conclusion"},
    {"name": "B 站抽奖日报", "repo": "zjuclaymore/bilibili-lucky-draw", "workflow": "bilibili-digest.yml", "verify": "conclusion"},
]
STATUS_TEXT = {"success": "成功", "running": "运行中", "failed": "失败", "none": "今天没有运行", "unknown": "无法确认", "error": "检查出错"}

TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """日志接口会 302 到带签名的下载地址；不自动跟随，避免把 Token 发给其它主机。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


class ApiError(Exception):
    def __init__(self, message, status=None, location=None):
        super().__init__(message)
        self.status = status
        self.location = location


def api(method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method, headers={
        "Authorization": "Bearer " + TOKEN, "Accept": "application/vnd.github+json",
        "User-Agent": "checkin-watchdog", "Content-Type": "application/json"})
    try:
        with OPENER.open(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as error:
        if 300 <= error.code < 400 and error.headers.get("Location"):
            raise ApiError("redirect", error.code, error.headers["Location"])
        raise ApiError("HTTP %s：%s" % (error.code, error.read().decode("utf-8", "replace")[:160]), error.code)
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise ApiError("%s（%s）" % (error, type(error).__name__))


def check_day(now=None):
    """要巡检的日期（北京时间）。

    GitHub 的定时任务只会晚点、不会提前：巡检排在下午，所以中午 12 点之后运行就查今天；
    若被拖到次日凌晨，查的仍是刚过去的那一天，不会把新的一天误判成「今天还没签到」。
    """
    now = now or datetime.now(BJ)
    if now.hour >= 12:
        return now.strftime("%Y-%m-%d")
    return (now - timedelta(days=1)).strftime("%Y-%m-%d")


def _bj(iso_text):
    return datetime.fromisoformat(iso_text.replace("Z", "+00:00")).astimezone(BJ)


def run_log(repo, run_id):
    """返回一次运行里所有已完成任务的日志文本。"""
    chunks = []
    for job in api("GET", "/repos/%s/actions/runs/%s/jobs" % (repo, run_id)).get("jobs", []):
        if job.get("status") != "completed":
            continue
        try:
            api("GET", "/repos/%s/actions/jobs/%s/logs" % (repo, job["id"]))
        except ApiError as error:
            if not error.location:
                raise
            with urllib.request.urlopen(error.location, timeout=60) as resp:
                chunks.append(resp.read().decode("utf-8", "replace"))
    return "\n".join(chunks)


def verify(repo, run, mode):
    """判断一次已完成的运行是否代表签到成功，返回 (是否成功, 说明)。"""
    if mode == "result_json":
        match = RESULT_LINE.search(run_log(repo, run["id"]))
        if not match:
            return False, "运行日志里没有签到结论行"
        try:
            result = json.loads(match.group(1))
        except ValueError:
            return False, "签到结论行无法解析"
        report = (result.get("checkin") or {}).get("report") or ""
        return bool(result.get("overall_ok")), report or ("脚本判定签到成功" if result.get("overall_ok") else "脚本判定签到未成功")
    if run.get("conclusion") == "success":
        return True, "运行结论：成功"
    return False, "运行结论：%s" % (run.get("conclusion") or "未知")


def check(target, day):
    """检查一个签到在 day 这天的状态，返回 {status, reason, link, running}。"""
    result = {"status": "none", "reason": "今天没有找到这个签到的运行记录", "link": "", "running": False}
    try:
        path = "/repos/%s/actions/workflows/%s/runs?per_page=30" % (target["repo"], urllib.parse.quote(target["workflow"], safe=""))
        runs = api("GET", path).get("workflow_runs", [])
    except ApiError as error:
        return dict(result, status="error", reason="无法读取运行记录：%s" % error)
    runs = [r for r in runs if _bj(r["created_at"]).strftime("%Y-%m-%d") == day]
    if not runs:
        return result
    runs.sort(key=lambda r: r["created_at"], reverse=True)
    active = [r for r in runs if r.get("status") != "completed"]
    if active:  # 还在跑：正常等待；跑了太久则视为卡住
        newest, hours = active[0], (datetime.now(BJ) - _bj(active[0]["created_at"])).total_seconds() / 3600
        if hours < STALE_HOURS:
            return dict(result, status="running", reason="有正在进行的运行，等待它结束", link=newest.get("html_url", ""), running=True)
        return dict(result, status="failed", reason="运行开始 %.0f 小时后仍处于 %s 状态，没有结束" % (hours, newest.get("status")),
                    link=newest.get("html_url", ""))
    done = [r for r in runs if r.get("conclusion") not in ("skipped", "cancelled")]
    if not done:
        return dict(result, status="failed", reason="今天的运行都被跳过或取消，没有真正执行签到", link=runs[0].get("html_url", ""))
    reason = result["reason"]
    for run in done:  # 最新的一次开始找，任何一次成功即算这天成功
        try:
            ok, text = verify(target["repo"], run, target["verify"])
        except ApiError as error:
            return dict(result, status="unknown", reason="读取运行结果失败：%s" % error, link=run.get("html_url", ""))
        if ok:
            return dict(result, status="success", reason=text, link=run.get("html_url", ""))
        reason = text
    return dict(result, status="failed", reason=reason, link=done[0].get("html_url", ""))


def dispatch(target):
    """补触发一次签到；返回错误说明，成功返回空字符串。"""
    try:
        branch = api("GET", "/repos/%s" % target["repo"]).get("default_branch", "main")
        api("POST", "/repos/%s/actions/workflows/%s/dispatches" % (target["repo"], target["workflow"]),
            {"ref": branch, "inputs": target.get("inputs") or {}})
        return ""
    except ApiError as error:
        return str(error)


def evaluate(day):
    return [dict(target, **check(target, day)) for target in TARGETS]


def send_mail(subject, body):
    user = os.environ.get("SMTP_USER", "").strip()
    code = os.environ.get("SMTP_AUTH_CODE", "").strip()
    if not user or not code:
        print("未配置 SMTP_USER / SMTP_AUTH_CODE，无法发送邮件：%s" % subject)
        return False
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = user
    message["To"] = RECIPIENT
    message.set_content(body)
    with smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=25, context=ssl.create_default_context()) as smtp:
        smtp.login(user, code)
        smtp.send_message(message)
    return True


def report_problems(states, day, retried):
    """打印全部结果；有未成功的签到才发邮件。返回是否存在未成功的签到。"""
    problems = [s for s in states if s["status"] != "success" and not s.get("running")]
    for s in states:
        print("  [%s] %s：%s" % (STATUS_TEXT[s["status"]], s["name"], s["reason"]))
    if not problems:
        print("全部 %d 项签到今天已成功，不发邮件。" % len([s for s in states if s["status"] == "success"]))
        return False
    lines = ["GitHub 上的签到巡检发现异常（%s）。" % day, ""]
    for s in problems:
        lines.append("● %s：%s" % (s["name"], STATUS_TEXT[s["status"]]))
        lines.append("   原因：%s" % s["reason"])
        if s["name"] in retried:
            lines.append("   巡检已自动补触发一次%s" % ("，但仍然没有成功" if retried[s["name"]] == "" else "，补触发失败：%s" % retried[s["name"]]))
        if s.get("link"):
            lines.append("   运行记录：%s" % s["link"])
        if s.get("hint"):
            lines.append("   处理方法：%s" % s["hint"])
        lines.append("")
    if len(problems) < len(states):
        lines.append("其余 %d 项今天正常。" % (len(states) - len(problems)))
    lines.append("")
    lines.append("说明：本邮件只在有签到未成功时发送。微软积分只在本机运行，由本机每日任务自己的失败邮件通知，不在本次巡检范围内。")
    try:
        sent = send_mail("签到巡检 · %d 项未成功（%s）" % (len(problems), "、".join(s["name"] for s in problems)), "\n".join(lines))
    except (OSError, smtplib.SMTPException) as error:
        print("异常邮件发送失败：%s（%s）" % (error, type(error).__name__))
        sent = False
    print("异常邮件%s" % ("已发送" if sent else "未能发送"))
    return True


def wait_for_runs(day, waiting, retried):
    """等待指定签到的运行结束：全部成功、或连续 4 轮没有任何运行在进行、或超时，三者任一先发生。"""
    idle, deadline = 0, time.monotonic() + RETRY_MINUTES * 60
    while time.monotonic() < deadline:
        time.sleep(30)
        states = evaluate(day)
        pending = [s for s in states if s["name"] in waiting]
        if all(s["status"] == "success" for s in pending):
            return states
        idle = idle + 1 if not any(s.get("running") for s in pending) else 0
        if idle >= 4:
            return states
    return evaluate(day)


def main(argv):
    day = check_day()
    print("巡检日期（北京时间）：%s（现在 %s）" % (day, datetime.now(BJ).strftime("%Y-%m-%d %H:%M")))
    if "--test-mail" in argv:
        ok = send_mail("签到巡检 · 测试邮件", "这是一封测试邮件，用来确认签到巡检的邮件通道可用。\n收到说明通道正常，无需处理。")
        print("测试邮件%s" % ("已发送" if ok else "发送失败"))
        return 0 if ok else 1
    if not TOKEN:
        subject = "签到巡检 · 未配置 Token"
        body = "仓库 Secret 里没有找到 WATCHDOG_GITHUB_TOKEN，巡检无法检查各签到是否成功。\n请在仓库 Settings - Secrets and variables - Actions 里添加该 Secret。"
        print(body)
        if "--dry-run" not in argv:
            send_mail(subject, body)
        return 1

    states = evaluate(day)
    retried = {}
    if "--dry-run" not in argv:
        running = [s["name"] for s in states if s.get("running")]
        if running:
            print("等待正在进行的运行结束：%s" % "、".join(running))
            states = wait_for_runs(day, running, retried)
        for s in states:
            if s["status"] in ("none", "failed", "unknown"):
                print("补触发：%s" % s["name"])
                retried[s["name"]] = dispatch(s)
        if retried:
            time.sleep(10)
            states = wait_for_runs(day, [n for n, e in retried.items() if e == ""], retried)
        for s in states:  # 补触发后等了很久还在跑：不能当作「正常运行中」放过，要让人知道
            if s["name"] in retried and s.get("running"):
                s.update(status="unknown", running=False, reason="巡检已补触发，但等待 %d 分钟后运行仍未结束" % RETRY_MINUTES)
    return 1 if report_problems(states, day, retried) else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as error:  # 巡检自身出错也要通知，不能静默失败
        print("巡检脚本异常：%s（%s）" % (error, type(error).__name__))
        if "--dry-run" not in sys.argv and "--test-mail" not in sys.argv:
            try:
                send_mail("签到巡检 · 脚本自身出错", "签到巡检脚本运行时出错，请查看 Actions 运行日志。\n错误：%s（%s）" % (error, type(error).__name__))
            except Exception as mail_error:
                print("异常邮件发送失败：%s" % mail_error)
        sys.exit(1)
