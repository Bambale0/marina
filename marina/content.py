import hashlib
import json

from flask import current_app, g, request
from . import body, object_get, offset, protected, reason, require
from .db import audit, insert, unpack, update

KINDS = {
    "funnel",
    "onboarding",
    "decision",
    "material",
    "method",
    "product",
    "policy",
    "exercise",
    "selection",
    "course",
    "template",
}


def material_source_digest(data):
    source = {key: data.get(key) for key in ("title", "text", "filename")}
    return hashlib.sha256(
        json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def current_offer(db, scope=None):
    """A MAX offer is a reviewed copy tied to the current shared commercial offer."""
    base = unpack(
        db.execute(
            "SELECT * FROM objects WHERE kind='template' AND status='published' "
            "AND json_extract(data,'$.type')='offer' "
            "AND coalesce(json_extract(data,'$.scope'),'')='' "
            "ORDER BY updated DESC,rowid DESC LIMIT 1"
        ).fetchone()
    )
    if scope != "max":
        return base
    if not base:
        return None
    return unpack(
        db.execute(
            "SELECT * FROM objects WHERE kind='template' AND status='published' "
            "AND json_extract(data,'$.type')='offer' "
            "AND json_extract(data,'$.scope')='max' "
            "AND json_extract(data,'$.source_offer_id')=? "
            "ORDER BY updated DESC,rowid DESC LIMIT 1",
            (base["id"],),
        ).fetchone()
    )


def actor_offer(db, actor):
    from .privacy import actor_is_max

    return current_offer(db, "max" if actor_is_max(db, actor) else None)


def register_content(app):
    @app.get("/api/offer")
    @protected()
    def published_offer():
        obj = actor_offer(g.db, g.actor["id"])
        require(obj, "Оферта пока не опубликована", 404)
        accepted = bool(
            g.db.execute(
                "SELECT 1 FROM objects WHERE kind='offer_acceptance' AND owner=? "
                "AND json_extract(data,'$.offer_id')=?",
                (g.actor["id"], obj["id"]),
            ).fetchone()
        )
        return {
            "id": obj["id"],
            "title": obj["data"]["title"],
            "text": obj["data"]["text"],
            "accepted": accepted,
        }

    @app.post("/api/offer-acceptances")
    @protected()
    def accept_offer():
        data = body()
        offer = actor_offer(g.db, g.actor["id"])
        require(offer, "Оферта пока не опубликована", 404)
        require(data.get("offer_id") == offer["id"], "Откройте актуальную редакцию оферты")

        from .screening import idempotent

        return idempotent(
            g.db,
            "offer-acceptance:" + g.actor["id"],
            offer["id"],
            {"offer_id": offer["id"]},
            lambda: insert(
                g.db,
                "offer_acceptance",
                {"offer_id": offer["id"], "accepted_at": g.now},
                g.now,
                g.actor["id"],
                status="recorded",
            ),
        )

    @app.get("/api/admin/onboarding-defaults/<age_group>")
    @protected(admin=True)
    def onboarding_defaults(age_group):
        from .onboarding import AGE_GROUPS, default_concerns

        require(age_group in AGE_GROUPS, "Выберите возрастную группу")
        return {
            "title": "Знакомство: " + AGE_GROUPS[age_group][0],
            "age_group": age_group,
            "concerns": default_concerns(age_group),
        }

    @app.get("/api/admin/content")
    @protected(admin=True)
    def list_content():
        kind = request.args.get("kind")
        term = "%" + request.args.get("q", "")[:100] + "%"
        order = "DESC" if request.args.get("order") == "desc" else "ASC"
        rows = g.db.execute(
            "SELECT * FROM objects WHERE kind IN ("
            + ",".join("?" for _ in KINDS)
            + ") AND status!='deleted' AND (? IS NULL OR kind=?) AND data LIKE ? ORDER BY created "
            + order
            + ",id "
            + order
            + " LIMIT 100 OFFSET ?",
            (*sorted(KINDS), kind, kind, term, offset()),
        )
        return {"items": [unpack(r) for r in rows]}

    @app.post("/api/admin/content")
    @protected(admin=True)
    def create_content():
        data = body()
        why = reason(data)
        require(data.get("kind") in KINDS, "Неизвестный тип материала")
        require(
            isinstance(data.get("title"), str) and 1 <= len(data["title"].strip()) <= 200,
            "Укажите название",
        )
        require(isinstance(data.get("data", {}), dict), "Неверные поля материала")
        obj = insert(
            g.db,
            data["kind"],
            {**data.get("data", {}), "title": data["title"].strip()},
            g.now,
        )
        audit(g.db, g.actor["id"], "content.create", obj, g.now, why)
        return obj, 201

    @app.get("/api/admin/content/<id>")
    @protected(admin=True)
    def read_content(id):
        obj = object_get(g.db, id)
        require(obj["kind"] in KINDS, "Материал не найден", 404)
        return obj

    @app.patch("/api/admin/content/<id>")
    @protected(admin=True)
    def edit_content(id):
        obj = object_get(g.db, id)
        data = body()
        why = reason(data)
        require(
            obj["kind"] in KINDS and obj["status"] == "draft",
            "Измените новую черновую версию",
            409,
        )
        require(
            data.get("revision") == obj["revision"],
            "Версия изменена, обновите страницу",
            409,
        )
        payload = data.get("data", obj["data"])
        require(isinstance(payload, dict), "Неверные поля")
        payload = {**payload, "title": data.get("title", obj["data"]["title"])}
        require(
            isinstance(payload["title"], str) and 1 <= len(payload["title"].strip()) <= 200,
            "Укажите название",
        )
        payload.pop("approval", None)
        if obj["kind"] == "material" and any(
            payload.get(key) != obj["data"].get(key) for key in ("title", "text", "filename")
        ):
            payload.pop("asset_id", None)
            payload.pop("render_source_sha256", None)
        updated = update(g.db, obj, g.now, payload)
        audit(g.db, g.actor["id"], "content.edit", updated, g.now, why, obj["revision"])
        return updated

    @app.get("/api/admin/content/<id>/preview")
    @protected(admin=True)
    def preview_content(id):
        obj = object_get(g.db, id)
        require(obj["kind"] in KINDS, "Материал не найден", 404)
        validate(obj)
        examples = []
        if obj["kind"] == "method":
            from .screening import score

            examples = [
                {
                    "answers": ex["answers"],
                    "expected": ex["score"],
                    "actual": score(obj["data"], ex["answers"]),
                }
                for ex in obj["data"]["examples"]
            ]
        return {
            "valid": True,
            "version": obj["revision"],
            "examples": examples,
            "content": obj["data"],
        }

    @app.post("/api/admin/content/<id>/<action>")
    @protected(admin=True)
    def content_action(id, action):
        obj = object_get(g.db, id)
        require(obj["kind"] in KINDS, "Материал не найден", 404)
        data = body()
        why = reason(data)
        require(
            data.get("revision") == obj["revision"],
            "Версия изменена, обновите страницу",
            409,
        )
        payload = {**obj["data"]}
        if action == "copy":
            payload.pop("approval", None)
            payload["previous_version"] = obj["id"]
            result = insert(g.db, obj["kind"], payload, g.now)
        elif action == "approve":
            require(obj["status"] == "draft", "Утверждать можно только черновик", 409)
            validate(obj)
            payload["approval"] = {
                "actor": g.actor["id"],
                "at": g.now,
                "revision": obj["revision"],
            }
            result = update(g.db, obj, g.now, payload, "approved")
        elif action == "publish":
            require(
                obj["status"] == "approved",
                "Сначала утвердите конкретную редакцию",
                409,
            )
            validate(obj)
            previous_id = payload.get("previous_version")
            visited = set()
            while previous_id and previous_id not in visited and len(visited) < 100:
                visited.add(previous_id)
                previous = object_get(g.db, previous_id, obj["kind"])
                if obj["kind"] in ("policy", "template") and payload.get("type") in (
                    "privacy",
                    "offer",
                ):
                    require(
                        previous["data"].get("scope") == payload.get("scope"),
                        "Нельзя заменять документ другой платформы",
                        409,
                    )
                if previous["status"] == "published":
                    archived = update(g.db, previous, g.now, status="archived")
                    audit(
                        g.db,
                        g.actor["id"],
                        "content.superseded",
                        archived,
                        g.now,
                        why,
                        previous["revision"],
                    )
                previous_id = previous["data"].get("previous_version")
            if obj["kind"] == "policy":
                for row in g.db.execute(
                    "SELECT * FROM objects WHERE kind='policy' AND status='published' AND id!=?",
                    (obj["id"],),
                ):
                    previous = unpack(row)
                    if previous["data"].get("type") != payload.get("type") or previous["data"].get(
                        "scope"
                    ) != payload.get("scope"):
                        continue
                    archived = update(g.db, previous, g.now, status="archived")
                    audit(
                        g.db,
                        g.actor["id"],
                        "content.superseded",
                        archived,
                        g.now,
                        why,
                        previous["revision"],
                    )
            result = update(g.db, obj, g.now, status="published")
        elif action == "delete":
            require(
                obj["status"] == "draft",
                "Удалить можно только неиспользованный черновик",
                409,
            )
            result = update(g.db, obj, g.now, status="deleted")
        elif action == "archive":
            require(obj["status"] != "archived", "Уже архивировано", 409)
            result = update(g.db, obj, g.now, status="archived")
        else:
            require(False, "Неизвестное действие", 404)
        audit(
            g.db,
            g.actor["id"],
            "content." + action,
            result,
            g.now,
            why,
            obj["revision"],
        )
        return result

    @app.post("/api/admin/content/<id>/asset")
    @protected(admin=True)
    def upload_asset(id):
        from .db import uid

        obj = object_get(g.db, id)
        require(
            obj["kind"] in ("exercise", "material") and obj["status"] == "draft",
            "Файлы добавляются к черновику",
        )
        why = reason({"reason": request.form.get("reason", "")})
        file = request.files.get("file")
        require(file, "Выберите файл")
        data = file.read(20 * 1024 * 1024 + 1)
        require(0 < len(data) <= 20 * 1024 * 1024, "Лимит файла 20 МБ")
        if obj["kind"] == "exercise":
            require(file.mimetype == "video/mp4" and data[4:8] == b"ftyp", "Нужен MP4-файл")
            from .media import verify_video

            verify_video(data)
        else:
            require(
                file.mimetype in ("application/pdf", "text/plain", "video/mp4"),
                "Разрешены PDF, текст и MP4",
            )
            if file.mimetype == "video/mp4":
                from .media import verify_video

                verify_video(data)
        id = uid()
        g.db.execute(
            "INSERT INTO blobs VALUES(?,?,?,?,?,?,?,?)",
            (
                id,
                g.actor["id"],
                "",
                obj["id"],
                file.mimetype,
                hashlib.sha256(data).hexdigest(),
                data,
                g.now,
            ),
        )
        audit(g.db, g.actor["id"], "content.asset", {"id": id}, g.now, why)
        return {"id": id, "mime": file.mimetype}, 201

    @app.get("/api/catalog/<kind>")
    @protected()
    def catalog(kind):
        require(
            kind in ("method", "product", "exercise", "course"),
            "Каталог не найден",
            404,
        )
        rows = [
            unpack(r)
            for r in g.db.execute(
                "SELECT * FROM objects WHERE kind=? AND status='published' ORDER BY created,id",
                (kind,),
            )
        ]
        if kind == "product":
            from .commerce import provider_enabled, rub_provider
            from .scope import service_enabled

            rows = [
                o
                for o in rows
                if service_enabled(g.db, o["data"].get("service"))
                and provider_enabled(
                    current_app,
                    "stars" if o["data"].get("currency") == "XTR" else rub_provider(current_app),
                )
            ]
        if kind == "exercise":
            from .scope import service_enabled

            if not service_enabled(g.db, "subscription"):
                rows = []
        subject_id = request.args.get("subject_id")
        if subject_id and kind in ("method", "course"):
            from . import age_months

            subject = object_get(g.db, subject_id, "subject", g.actor["id"])
            months = age_months(subject["data"]["birth_date"], g.now)
            rows = [
                o
                for o in rows
                if o["data"].get("audience") == subject["data"]["kind"]
                and o["data"].get("min_months", 0) <= months <= o["data"].get("max_months", 1440)
            ]
        from .views import catalog_view

        return {"items": [catalog_view(o) for o in rows]}


def validate(obj):
    d = obj["data"]
    if obj["kind"] == "funnel":
        from .funnel import validate_funnel

        validate_funnel(d)
    if obj["kind"] == "onboarding":
        from .onboarding import validate_screen

        validate_screen(d)
    if obj["kind"] in ("decision", "material"):
        require(
            d.get("owner") and d.get("status"),
            "Укажите владельца и состояние готовности",
        )
    if obj["kind"] == "material" and d.get("text"):
        import re

        require(
            isinstance(d["text"], str)
            and 1 <= len(d["text"]) <= 50000
            and isinstance(d.get("filename"), str)
            and re.fullmatch(r"[A-Za-z0-9_-]+\.pdf", d["filename"]),
            "Для текстового материала укажите текст и имя PDF латиницей",
        )
        if d.get("asset_id"):
            require(
                d.get("render_source_sha256") == material_source_digest(d),
                "Текст PDF изменён; сформируйте файл заново",
            )
    if obj["kind"] == "method":
        from .screening import validate_method

        validate_method(d)
    if obj["kind"] == "product":
        require(
            d.get("service") in ("pdf", "case", "subscription", "course", "booking", "guide"),
            "Выберите услугу",
        )
        require(
            type(d.get("amount")) is int
            and d["amount"] > 0
            and d.get("currency") in ("RUB", "XTR"),
            "Укажите цену в копейках RUB или целых XTR",
        )
        require(d.get("terms"), "Укажите условия покупки")
        if d["service"] in ("subscription", "course"):
            require(
                type(d.get("period_hours")) is int and d["period_hours"] > 0,
                "Укажите срок доступа",
            )
        require(d.get("launch_approved") is True, "Подтвердите выполнение условий запуска")
        if d["service"] == "guide":
            from .funnel import AGES, material_asset

            require(d.get("age_group") in AGES, "Выберите возраст руководства")
            material_asset(g.db, d.get("material_id"))
    if obj["kind"] == "product" and d.get("service") == "case":
        require(
            isinstance(d.get("case_questions"), list) and d["case_questions"],
            "Добавьте вопросы анкеты разбора",
        )
        seen = set()
        for q in d["case_questions"]:
            require(
                isinstance(q, dict)
                and isinstance(q.get("id"), str)
                and q["id"] not in seen
                and q.get("text"),
                "Нужны уникальные ID и тексты вопросов",
            )
            seen.add(q["id"])
    if obj["kind"] in ("exercise", "course", "selection"):
        require(d.get("source") and d.get("instructions"), "Нужны источник и инструкция")

    if obj["kind"] == "policy":
        require(
            d.get("type")
            in (
                "commerce",
                "operations",
                "privacy",
                "training",
                "ai",
                "consultation_routes",
                "neurocoins",
            ),
            "Укажите тип правил",
        )
        guide_commerce = d.get("type") == "commerce" and d.get("scope") in ("guide", "consultation")
        require(d.get("terms") or guide_commerce, "Укажите условия и основание решения")
        if d["type"] == "neurocoins":
            from .neurocoins import validate_policy

            validate_policy(d)
        if d["type"] == "consultation_routes":
            from .consultation_journey import validate_routes

            validate_routes(g.db, d)
        if d["type"] == "privacy":
            for key in (
                "require_representative_confirmation",
                "require_marketing_consent",
                "max_processing_approved",
            ):
                require(
                    key not in d or type(d[key]) is bool,
                    "Подтверждения должны быть логическими значениями",
                )
            for key in ("consent_text", "marketing_consent_text"):
                require(
                    key not in d or isinstance(d[key], str), "Текст согласия должен быть строкой"
                )
            require(
                not d.get("require_representative_confirmation")
                or bool(d.get("consent_text", "").strip()),
                "Добавьте отдельный текст согласия",
            )
            if d.get("max_processing_approved") is True:
                require(
                    d.get("require_marketing_consent") is True
                    and bool(d.get("marketing_consent_text", "").strip())
                    and bool(d.get("consent_text", "").strip()),
                    "Для MAX согласуйте отдельные тексты обработки данных и маркетинга",
                )
        if d["type"] == "commerce":
            if guide_commerce:
                offer = g.db.execute(
                    "SELECT 1 FROM objects WHERE id=? AND kind='template' AND status='published' "
                    "AND json_extract(data,'$.type')='offer'",
                    (d.get("offer_template_id"),),
                ).fetchone()
                require(offer, "Выберите опубликованную оферту")
                require(
                    type(d.get("quote_ttl_seconds")) is int
                    and d["quote_ttl_seconds"] > 0
                    and d.get("late_payment") == "review",
                    "Укажите срок расчёта и порядок поздней оплаты",
                )
                return
            require(
                d.get("family_at") == "quote"
                and type(d.get("include_future")) is bool
                and d.get("rank") == "first_paid_then_created"
                and d.get("rounding") == "half_up",
                "Выберите поддерживаемые правила семьи и округления",
            )
            require(
                d.get("trial_purchase") in ("immediately", "after_trial")
                and d.get("late_payment") == "review",
                "Укажите правило trial и поздней оплаты",
            )
            require(
                all(
                    type(d.get(k)) is int and d[k] > 0
                    for k in (
                        "quote_ttl_seconds",
                        "renewal_window_hours",
                        "max_future_periods",
                    )
                ),
                "Укажите срок расчёта, окно продления и лимит будущих периодов",
            )

    if obj["kind"] == "exercise":
        require(
            all(
                type(d.get(k)) is int
                for k in ("duration_seconds", "min_months", "max_months", "difficulty")
            )
            and 1 <= d["duration_seconds"] <= 900
            and 36 <= d["min_months"] <= d["max_months"] <= 132,
            "Укажите длительность, сложность и возраст 3–10 лет в месяцах",
        )
        require(
            d.get("rights") and d.get("video_id") and d.get("video_verified") is True,
            "Нужны права, сохранённое видео и подтверждение просмотра",
        )
        require(
            g.db.execute("SELECT 1 FROM blobs WHERE id=?", (d["video_id"],)).fetchone(),
            "Видео не сохранено",
        )
        require(
            all(
                isinstance(d.get(k, []), list) and all(isinstance(v, str) for v in d.get(k, []))
                for k in ("equipment", "exclusions")
            ),
            "Оборудование и ограничения должны быть списками",
        )
    if obj["kind"] == "selection":
        require(
            type(d.get("min_seconds")) is int
            and type(d.get("max_seconds")) is int
            and 600 <= d["min_seconds"] <= d["max_seconds"] <= 900
            and type(d.get("difficulty")) is int
            and d.get("examples"),
            "Нужны длительность 10–15 минут, сложность и контрольные примеры",
        )
    if obj["kind"] == "selection":
        allowed = d.get("allowed_difficulties") or [d["difficulty"]]
        require(
            isinstance(allowed, list)
            and all(type(v) is int for v in allowed)
            and d["difficulty"] in allowed,
            "Задайте допустимые уровни сложности",
        )
        mapping = d.get("adaptation", {})
        require(
            isinstance(mapping, dict)
            and set(mapping) <= {"easy", "hard", "suitable", "stop"}
            and all(type(v) is int and v in allowed for v in mapping.values()),
            "Адаптация должна оставаться в утверждённых уровнях",
        )
    if obj["kind"] == "course":
        require(
            d.get("rights")
            and d.get("audience") in ("adult", "child")
            and type(d.get("min_months")) is int
            and type(d.get("max_months")) is int
            and d["min_months"] <= d["max_months"],
            "Укажите права и аудиторию курса",
        )
        require(isinstance(d.get("lessons"), list) and d["lessons"], "Добавьте уроки")
        seen = set()
        for lesson in d["lessons"]:
            require(
                isinstance(lesson, dict)
                and isinstance(lesson.get("id"), str)
                and lesson["id"] not in seen
                and lesson.get("title")
                and lesson.get("text"),
                "Каждый урок должен иметь уникальный ID, название и материал",
            )
            require(
                set(lesson.get("requires", [])) <= seen,
                "Предпосылки урока должны ссылаться на предыдущие уроки",
            )
            for id in lesson.get("exercise_ids", []):
                exercise = object_get(g.db, id, "exercise")
                require(
                    exercise["status"] == "published",
                    "Урок ссылается на неопубликованное упражнение",
                )
            seen.add(lesson["id"])
        modules = d.get("modules", [])
        require(isinstance(modules, list), "Неверные модули")
        module_ids = set()
        assigned = []
        for module in modules:
            require(
                isinstance(module, dict)
                and isinstance(module.get("id"), str)
                and module["id"] not in module_ids
                and module.get("title"),
                "Нужны уникальные ID и названия модулей",
            )
            require(
                isinstance(module.get("lesson_ids"), list)
                and module["lesson_ids"]
                and set(module["lesson_ids"]) <= seen,
                "Модуль должен содержать существующие уроки",
            )
            require(
                set(module.get("requires", [])) <= module_ids,
                "Предпосылки должны ссылаться на предыдущие модули",
            )
            module_ids.add(module["id"])
            assigned.extend(module["lesson_ids"])
        if modules:
            require(
                len(assigned) == len(set(assigned)) and set(assigned) == seen,
                "Каждый урок должен входить ровно в один модуль",
            )

    if obj["kind"] == "policy" and d["type"] == "training":
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(d.get("timezone", ""))
        except (ValueError, ZoneInfoNotFoundError):
            require(False, "Нужен часовой пояс IANA")
        require(
            d.get("trial_hours") == 72 and d.get("expiry") == "block",
            "Подтвердите 72 часа trial и остановку доступа при истечении",
        )

    if obj["kind"] == "policy" and d["type"] == "ai":
        require(
            isinstance(d.get("model"), str)
            and d["model"].strip()
            and type(d.get("max_output_tokens")) is int
            and 1 <= d["max_output_tokens"] <= 10000
            and type(d.get("daily_jobs")) is int
            and 1 <= d["daily_jobs"] <= 1000,
            "Задайте модель и лимиты ИИ",
        )
    if obj["kind"] == "policy" and d["type"] == "privacy":
        require(
            type(d.get("media_max_bytes")) is int
            and 1 <= d["media_max_bytes"] <= 20 * 1024 * 1024
            and type(d.get("retention_days")) is int
            and d["retention_days"] > 0,
            "Укажите лимит файлов до 20 МБ и срок хранения",
        )
    if obj["kind"] == "template":
        if d.get("type") == "offer" and d.get("scope") == "max":
            base = current_offer(g.db)
            require(
                base and d.get("source_offer_id") == base["id"],
                "Привяжите оферту MAX к действующей общей оферте",
            )
        require(
            d.get("type") and isinstance(d.get("text"), str) and d["text"].strip(),
            "Укажите тип и текст шаблона",
        )

    if obj["kind"] == "policy" and d["type"] == "operations":
        from urllib.parse import urlsplit

        require(
            "max_sales_approved" not in d or type(d["max_sales_approved"]) is bool,
            "Согласование продаж MAX должно быть логическим значением",
        )
        for key in ("max_group_url", "max_specialist_contact_url"):
            if key in d:
                link = d[key]
                require(isinstance(link, str), "Ссылка MAX должна быть строкой")
                if link:
                    parsed = urlsplit(link)
                    require(
                        parsed.scheme == "https"
                        and parsed.hostname == "max.ru"
                        and not parsed.username
                        and not parsed.password,
                        "Укажите HTTPS-ссылку на max.ru",
                    )
        if "followup_interval_overrides" in d:
            overrides = d["followup_interval_overrides"]
            require(isinstance(overrides, dict), "Интервалы касаний задаются по аккаунтам")
            for account_id, seconds in overrides.items():
                require(
                    isinstance(account_id, str)
                    and g.db.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone(),
                    "Выберите существующий аккаунт для интервала касаний",
                )
                require(
                    type(seconds) is int and 60 <= seconds <= 86400,
                    "Интервал касаний — целое число секунд от 60 до 86400",
                )
        if "enabled_services" in d:
            from .scope import SERVICES

            require(
                isinstance(d["enabled_services"], list)
                and all(isinstance(v, str) and v in SERVICES for v in d["enabled_services"])
                and len(d["enabled_services"]) == len(set(d["enabled_services"])),
                "Выберите доступные услуги без повторов",
            )
        require(
            type(d.get("pause_sales", True)) is bool
            and type(d.get("max_open_orders", 0)) is int
            and d.get("max_open_orders", 0) >= 0,
            "Неверные лимиты приёма",
        )
        for k in ("sla_reminder_hours", "renewal_reminder_hours"):
            require(
                isinstance(d.get(k, []), list)
                and all(type(v) is int and 0 <= v <= 8760 for v in d.get(k, [])),
                "Напоминания задаются целыми часами до срока",
            )
