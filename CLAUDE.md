# محاسبة المواشي — تعليمات العمل على المشروع

نظام محاسبة تجاري حقيقي لمزارع المواشي (وليس نموذجًا تجريبيًا):
خادم Django 6 + DRF، وتطبيق Flutter في `livestock_app/`، والنشر على Render مع PostgreSQL.

## قواعد ثابتة

- **الرد بالعربية دائمًا**، وكل نص يراه المستخدم في الواجهة والرسائل بالعربية.
- **خمسة تطبيقات Django فقط**: `core`, `accounts`, `herd`, `transactions`, `reports`. لا تُنشئ تطبيقًا جديدًا.
- **لا حذف لملفات أو بيانات** إلا بعد نسخة احتياطية وموافقة صريحة من صاحب المشروع.
- **المال `Decimal` دائمًا** (لا `float`)، و**عدد الرؤوس عدد صحيح**.
- **خطوة بخطوة**: لكل تغيير اختبار، ولا ننتقل للخطوة التالية قبل نجاح الاختبارات.
- **حكم واضح في نهاية كل مهمة**: `READY` أو `NOT_READY` مع الدليل (عدد الاختبارات، نتيجة الفحوص).
- **القوالب**: HTML وCSS وJS في ملف واحد لكل صفحة، مع `templates/header.html` و`templates/footer.html` المشتركين.
- **لا أسرار في Git**: لا توكنات ولا كلمات سر ولا ملفات `.env`. ملف `scripts/check_wa_token.ps1` ومجلد `.claude/` لا يُرفعان.

## طريقة العمل مع صاحب المشروع

- عندما يقول «اختار» أو «أفوضك»: اختر بنفسك، واذكر اختيارك وسببه، ونفّذ بدون إعادة السؤال.
- الدمج في `main` يعني نشرًا على الخادم الحقيقي: يحتاج كلمة صريحة مثل «ادمجه».
- كل تغيير في فرع مستقل وطلب دمج (PR). المراجعة الآلية (Sourcery وCodex) تُقرأ وتُصلح ملاحظاتها أو يُرد عليها بالسبب قبل الدمج.

## الأوامر

```bash
.venv/Scripts/python.exe manage.py test                       # كل الاختبارات
.venv/Scripts/python.exe manage.py makemigrations --check --dry-run
.venv/Scripts/python.exe -m ruff check <الملفات المعدلة>
```

اختبارات التزامن (`transactions/test_concurrency.py`) تُتخطى على SQLite وتعمل على PostgreSQL فقط.
تشغيلها من PowerShell بحاوية مؤقتة:

```powershell
docker run -d --name livestock-pg-test -e POSTGRES_USER=livestock -e POSTGRES_PASSWORD=localtest -e POSTGRES_DB=livestock -p 127.0.0.1:5433:5432 postgres:16-alpine
# انتظر حتى يقبل PostgreSQL الاتصال عبر TCP (الخادم المؤقت أثناء التهيئة لا يستمع على TCP)، بحد 60 ثانية
$n = 0; do { Start-Sleep -Seconds 1; $n++; docker exec livestock-pg-test pg_isready -h 127.0.0.1 -U livestock -q } until ($LASTEXITCODE -eq 0 -or $n -ge 60)
if ($LASTEXITCODE -ne 0) { throw "PostgreSQL لم يبدأ: تأكد أن Docker Desktop يعمل" }
$env:DATABASE_URL = "postgres://livestock:localtest@127.0.0.1:5433/livestock"
.venv\Scripts\python.exe manage.py test --noinput
Remove-Item Env:DATABASE_URL
docker rm -f livestock-pg-test
```

على Windows: إذا ظهر خطأ ترميز عند طباعة العربية فاستخدم `PYTHONIOENCODING=utf-8`.
ملفات PowerShell التي فيها عربية تُحفظ بترميز UTF-8 **مع BOM**، وإلا يفشل تشغيلها في PowerShell 5.1.

## البنية المهمة

- **`transactions/services.py`** هو المدخل الوحيد لعمليات الشراء والبيع والسداد والإلغاء والمرتجع،
  وتستدعيه واجهات الويب وواجهة التطبيق (Token API) ولوحة الإدارة. لا تكتب منطق مخزون أو مبالغ في الـ views.
  - يقفل المزرعة (`select_for_update`) قبل أي تغيير في المخزون أو المبالغ.
  - الأخطاء تُرفع كـ `ServiceError(code, message, status)`.
  - تكرار الطلب آمن عبر `idempotency_key` للعمليات والسدادات.
- **قواعد محاسبية متفق عليها**:
  - البيع الذي عليه أي سداد **لا يُلغى**؛ تصحيحه يكون بـ **مرتجع**.
  - المرتجع كامل: يعيد الرؤوس للمخزون، ويصفّر ذمة العميل، ويُبقي السدادات ظاهرة كمبلغ مستحق الاسترداد.
  - لا سداد جديد على بيع له مرتجع مرحّل (محمي في الخدمة وفي `Payment.save`).
  - المرتجع متاح للبيع والشراء فقط.
- **التقارير** (`reports/`): المبيعات والمشتريات صافية بعد طرح المرتجع **في تاريخ المرتجع نفسه**،
  والمتبقي من `open_receivables` فقط، وكل تقرير يُقرأ من لقطة واحدة للقاعدة (`report_snapshot`).
  مدى الملخص وPDF بحد أقصى 366 يومًا، والتحليلات 180 يومًا.
- **الإنتاج**: `render.yaml` يشغّل gunicorn بطريقة WSGI (`gthread`)، و`build.sh` ينفّذ `migrate` عند كل نشر.
  الإعدادات في `livestock/settings_production.py`.
