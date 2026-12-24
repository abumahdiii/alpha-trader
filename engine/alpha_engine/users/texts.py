"""The one catalog of the Persian texts of the accounts / plans / user panel (P7). P5 adds the English column; the
pages keep their own JS catalog object (``I18N`` in ``users/static/*.html``)."""

from __future__ import annotations

T: dict[str, str] = {
    "login_failed": "نام کاربری یا رمز درست نیست.",
    "login_locked": "به‌دلیل تلاش‌های ناموفق، حساب چند دقیقه قفل است. بعدا دوباره امتحان کنید.",
    "login_throttled": "تلاش ناموفق زیاد از این نشانی. چند دقیقه بعد دوباره امتحان کنید.",
    "need_login": "ابتدا وارد شوید.",
    "need_admin": "این بخش فقط برای ادمین است.",
    "csrf": "نشانه امنیتی درخواست معتبر نیست؛ صفحه را تازه کنید.",
    "db_error": "پایگاه داده کاربران خوانده نشد.",
    "no_account": "این بخش حساب کاربری لازم دارد؛ ابتدا با فرمان create-admin یک ادمین بسازید و وارد شوید.",
    "first_admin": "اول یک حساب ادمین بسازید (فرمان create-admin یا همین فرم با نقش admin).",
    "old_password": "رمز فعلی درست نیست.",
    "self_disable": "حساب خودتان را نمی‌توانید غیرفعال کنید یا نقشش را بردارید.",
    "last_admin": "آخرین ادمین فعال را نمی‌توانید غیرفعال کنید یا نقشش را بردارید.",
    "not_shown": "این سیگنال برای شما نمایش داده نشده است.",
    "balance_needed": "برای محاسبه حجم، موجودی حساب را در تنظیمات خودتان وارد کنید.",
    "bad_number": "عدد معتبر نیست.",
    "risk_pct_range": "درصد ریسک باید بیشتر از ۰ و حداکثر ۱۰ باشد.",
    "risk_usd_range": "ریسک دلاری باید بیشتر از ۰ و کمتر از موجودی باشد.",
    "telegram_off": "ربات تلگرام روی این سرور روشن نیست.",
    "tg_linked": "اتصال انجام شد. از این پس سیگنال‌های شما (طبق پلن) به همین چت می‌آید.",
    "tg_bad_code": "کد نامعتبر یا منقضی است. از صفحه کاربری کد تازه بگیرید.",
    "tg_too_many": "تلاش زیاد. چند دقیقه بعد دوباره امتحان کنید.",
    "tg_how": "برای اتصال، در صفحه کاربری «کد تلگرام» بگیرید و اینجا بفرستید: /link <کد>",
    "tg_admin_chat": "این چت ادمین است و به حساب کاربری وصل نمی‌شود.",
    "tg_unlinked": "اتصال تلگرام برداشته شد.",
    "server_no_admin": ("روی نشانی غیر از 127.0.0.1 بدون حساب ادمین اجرا نمی‌شود. اول بسازید:\n"
                        "  python -m alpha_engine.tools.users create-admin --username <نام>"),
    "server_no_tls": ("روی نشانی غیر از 127.0.0.1 بدون HTTPS اجرا نمی‌شود: SIGNALS_UI_SSL_CERTFILE و "
                      "SIGNALS_UI_SSL_KEYFILE را در .env بگذارید (یا پشت Caddy روی 127.0.0.1 اجرا کنید)، "
                      "یا آگاهانه --insecure-http بدهید."),
    "server_tls_pair": "SIGNALS_UI_SSL_CERTFILE و SIGNALS_UI_SSL_KEYFILE باید با هم تنظیم شوند و فایلشان باشد.",
}

__all__ = ["T"]
