"""The page an AI app's sign-in ends on when Notes can't even send the person back to that app.

It is opened in the person's browser, on the API's own address, so it can't ask the web app for its language: it takes the
first one of the browser's that the app speaks (like src/i18n/languages.js there). Terms: src/i18n/GLOSSARY.md.
"""
import html

from flask import request

# (what the page says for each reason, after its heading and before the details)
TEXTS = {
    "en": {
        "heading": "This app can't connect to Cloud Notepad",
        "unknown": "Cloud Notepad doesn't know this app. Remove the connection in the app and add it again.",
        "address": "The app wants to go back to an address it isn't registered for. Remove the connection in the app and add "
                   "it again.",
        "busy": "Too many apps are connecting right now. Try again in a few seconds.",
        "often": "Too many tries. Wait a minute and try again.",
        "broken": "Cloud Notepad can't read what the app says about itself, or there is a mistake in it. Try again later. "
                  "If that doesn't help, send this to the people who make the app:",
    },
    "ja": {
        "heading": "このアプリはCloud Notepadに接続できません",
        "unknown": "このアプリは登録されていません。アプリ側で接続を削除して、もう一度追加してください。",
        "address": "アプリが、登録されていないアドレスに戻ろうとしています。アプリ側で接続を削除して、もう一度追加してください。",
        "busy": "現在、多くのアプリが接続中です。数秒後にもう一度お試しください。",
        "often": "試行回数が多すぎます。1分ほど待ってから、もう一度お試しください。",
        "broken": "アプリが公開している自身の情報を読み取れないか、内容に誤りがあります。時間をおいてもう一度お試しください。それでも接続できない場合は、"
                  "次の内容をアプリの開発元に伝えてください。",
    },
    "zh-Hans": {
        "heading": "此应用无法连接到 Cloud Notepad",
        "unknown": "Cloud Notepad 不认识此应用。请在该应用中删除连接，然后重新添加。",
        "address": "此应用要返回的地址未经登记。请在该应用中删除连接，然后重新添加。",
        "busy": "当前有太多应用正在连接，请过几秒再试。",
        "often": "尝试次数过多，请等一分钟再试。",
        "broken": "无法读取此应用提供的自身信息，或其中有误。请稍后再试。如果仍然无法连接，请将以下内容发给应用的开发者：",
    },
    "zh-Hant": {
        "heading": "這個應用程式無法連結到 Cloud Notepad",
        "unknown": "Cloud Notepad 不認得這個應用程式。請在該應用程式中移除連結，然後重新加入。",
        "address": "這個應用程式要返回的網址未經登記。請在該應用程式中移除連結，然後重新加入。",
        "busy": "目前有太多應用程式正在連結，請過幾秒再試。",
        "often": "嘗試次數過多，請等一分鐘再試。",
        "broken": "無法讀取這個應用程式提供的自身資訊，或其中有誤。請稍後再試。如果仍然無法連結，請將以下內容傳給應用程式的開發者：",
    },
}


def _language():
    """The first of the browser's languages that TEXTS has, else English."""
    for tag in request.accept_languages.values():
        name, *rest = tag.lower().replace("_", "-").split("-")
        if name == "zh":
            return "zh-Hant" if "hant" in rest or ("hans" not in rest and {"tw", "hk", "mo"} & set(rest)) else "zh-Hans"
        if name in TEXTS:
            return name
    return "en"


def error_page(reason, details=None, status=400):
    """reason: a key of TEXTS. details: what is wrong exactly, in English for the app's developers."""
    lang = _language()
    say = TEXTS[lang]
    more = f"<p lang=en style='font:.875rem ui-monospace,monospace;overflow-wrap:anywhere'>{html.escape(details)}</p>" if details else ""
    body = (f"<!doctype html><html lang={lang}><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<meta name=color-scheme content='light dark'><title>{say['heading']}</title>"
            f"<body style='font:1rem/1.6 system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1.25rem;"
            f"text-wrap:pretty;word-break:{'auto-phrase' if lang == 'ja' else 'normal'}'>"
            f"<h1 style='font-size:1.25rem;line-height:1.4'>{say['heading']}</h1><p>{say[reason]}</p>{more}</body></html>")
    return body, status, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", "Vary": "Accept-Language"}
