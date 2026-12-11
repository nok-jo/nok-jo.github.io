---
title: Row Level Lock و select_for_update در Django
tags:
  - django
  - postgresql
  - concurrency
  - transaction
  - select_for_update
reviewed: 2026-12-10
tested_with: "Django 6 · PostgreSQL"
---

## خلاصه

Row Level Lock یعنی به دیتابیس بگیم: من با این ردیف کار دارم و تا وقتی Transaction من به پایان نرسیده، عملیات متعارض روی این ردیف نباید به‌صورت هم‌زمان انجام بشه. توی Django این کار با `select_for_update()` انجام می‌شه.

این عملیات متعارض می‌تونه به‌روزرسانی یا گرفتن قفل ناسازگار روی اون ردیف باشه؛ در این صورت باید منتظر بمونه.

## مثال

مثلاً فرض کنیم توی یک فروشگاه آنلاین آخرین موجودی یک محصول توی انبار وجود داره.

شخص اول درخواست خرید می‌ده. در حین اینکه فرایند نهایی‌سازی سفارش در حال انجامه، شخص دوم هم درخواست خرید همون محصول رو می‌ده.

شخص اول با استفاده از `SELECT FOR UPDATE` ردیف مربوط به محصول رو قفل می‌کنه. حالا شخص دوم برای گرفتن همین قفل باید منتظر بمونه تا Transaction اول به پایان برسه.

دو حالت پیش میاد:

- **Transaction اول موفقیت‌آمیز تموم می‌شه:** شخص دوم بعد از آزاد شدن قفل، آخرین وضعیت محصول رو می‌بینه و متوجه می‌شه که موجودی به اتمام رسیده.

- **Transaction اول با شکست مواجه می‌شه:** تغییرات Transaction اول Rollback می‌شن و قفل آزاد می‌شه. در نتیجه شخص دوم می‌تونه عملیات خرید رو انجام بده، البته به شرطی که موجودی کافی باشه.

## مسئله

اگه قفلی نداشته باشیم چه مشکلی به وجود میاد؟

فرض کنیم همون مثال فروشگاه آنلاین رو داریم. هر دو شخص تقریباً هم‌زمان درخواست خرید می‌دن و هر دو آخرین موجودی انبار رو می‌بینن.

در نهایت هر دو درخواست با موفقیت انجام می‌شن و یک محصول به دو نفر فروخته می‌شه!

به این مشکل `Overselling` می‌گیم که یکی از نتایج Race Condition در مدیریت موجودی محصولات هست.

مشکل دیگه‌ای که ممکنه در چنین شرایطی به وجود بیاد `Lost Update` هست؛ یعنی دو Transaction تغییراتی روی یک مقدار انجام می‌دن، اما یکی از تغییرات به دلیل تداخل با Transaction دیگه از بین می‌ره.

## شرح مفهوم

ما قابلیت قفل سطح ردیف رو در PostgreSQL داریم و با `SELECT FOR UPDATE` می‌تونیم مشخص کنیم که هر Transaction با کدوم ردیف‌ها کار داره و می‌خوایم تا پایان Transaction اون ردیف‌ها قفل بشن.

در واقع وقتی یک Transaction با استفاده از `SELECT FOR UPDATE` یک ردیف رو قفل می‌کنه، Transaction دیگه نمی‌تونه قفل متعارضی روی همون ردیف بگیره یا اون رو به‌صورت متعارض تغییر بده، تا زمانی که قفل آزاد بشه.

نکته مهم اینه که قفل تا پایان Transaction حفظ می‌شه؛ بنابراین باید از `transaction.atomic()` استفاده کنیم.

توی Django با `transaction.atomic()` و `select_for_update` پیاده می‌شه:

```python
from django.db import transaction
from product.models import Product

with transaction.atomic():
    product = (
        Product.objects
        .select_for_update()
        .get(pk=product_id)
    )

    if not product.is_active:
        raise ValueError("Product is inactive")

    if product.stock < quantity:
        raise ValueError("Insufficient stock")

    product.stock -= quantity
    product.save(update_fields=["stock"])
```

در این مثال:

1. با ورود به `atomic` یک Transaction شروع می‌شه.

2. با اجرای `get()` کوئری به دیتابیس ارسال می‌شه و ردیف محصول قفل می‌شه.

3. موجودی محصول بررسی می‌شه.

4. موجودی کاهش پیدا می‌کنه و تغییرات ذخیره می‌شن.

5. با خروج موفق از `atomic`، Transaction Commit و قفل آزاد می‌شه.

اگر در حین اجرای عملیات خطایی رخ بده، Transaction به‌صورت خودکار Rollback می‌شه.

## کجا باهاش برخورد کردم

داخل پروژه‌ی اوپن‌سورس Digichera که یه مارکت‌پلیس چندفروشنده مثل باسلام هست. یعنی یه خریدار توی یک سفارش می‌تونه از چند فروشگاه خرید کنه.

حالا به‌جز داستان‌های مربوط به Race Condition که برای موجودی کالا به وجود میاد، هر کدوم از فروشگاه‌ها و محصولاتشون می‌تونن فعال یا غیرفعال باشن.

پس قبل از نهایی‌سازی سفارش، ردیف‌های مربوط به فروشگاه‌ها و محصولات رو قفل کردم و بعد فعال بودن فروشگاه و محصولات رو بررسی کردم. علاوه بر این‌ها، ردیف سبد خرید (`Cart`) رو هم اول ویو قفل کردم؛ این‌طوری دو درخواست `checkout` روی یک سبد خرید نمی‌تونن هم‌زمان اجرا بشن.

چون ردیف‌ها قفل شده بودن، دیگه خیالم از بابت تغییر هم‌زمان موجودی محصولات راحت بود و می‌تونستم فرایند Checkout رو ادامه بدم.

من برای جلوگیری از Deadlock احتمالی، ردیف‌های فروشگاه و محصولات رو بر اساس `pk` (همون `id`) با استفاده از `order_by` مرتب کردم تا Transactionها ترتیب یکسانی برای گرفتن قفل‌ها داشته باشن.

این کار احتمال Deadlock رو کاهش می‌ده، اما تضمین نمی‌کنه که هیچ‌وقت Deadlock اتفاق نیفته.

کد این بخش رو می‌تونید [توی ریپوی پروژه](https://github.com/EhsanBarghamadi/Digichera/blob/c9629045ed4e2cd90b441d1129a1b7afc0f573c4/order/views.py#L23-L53) ببینید.

## اشتباهات رایج / نکته‌های ریز

- یادمون باشه اول باید بررسی کنیم که آیا دیتابیسی که داریم ازش استفاده می‌کنیم از قابلیت `SELECT FOR UPDATE` پشتیبانی می‌کنه یا نه. مثلاً SQLite برخلاف PostgreSQL از این قابلیت به شکل مورد انتظار Django پشتیبانی نمی‌کنه و `select_for_update()` در اون عملاً قفلی ایجاد نمی‌کنه.

- استفاده اشتباه از این قابلیت می‌تونه باعث مشکلاتی مثل `Deadlock` بشه.

    فرض کنیم Transaction اول ردیف A رو قفل کرده و منتظر آزاد شدن ردیف B هست. از طرف دیگه Transaction دوم ردیف B رو قفل کرده و منتظر آزاد شدن ردیف A هست.

    اینجا هر دو Transaction منتظر یکدیگر می‌مونن و یک چرخه انتظار ایجاد می‌شه که بهش Deadlock می‌گیم.

    در PostgreSQL معمولاً دیتابیس این وضعیت رو تشخیص می‌ده و یکی از Transactionها رو متوقف و Rollback می‌کنه تا چرخه انتظار شکسته بشه.

- استفاده از `select_for_update()` خارج از یک Transaction فعال در دیتابیس‌هایی مثل PostgreSQL خطا ایجاد می‌کنه.

- فراموش نکنیم که QuerySetهای Django تنبل (Lazy) هستن؛ صرفاً نوشتن `select_for_update()` باعث قفل شدن ردیف نمی‌شه. قفل زمانی گرفته می‌شه که QuerySet ارزیابی و کوئری اجرا بشه.

- قفل تا پایان Transaction باقی می‌مونه؛ بنابراین بهتره مدت زمان Transaction رو تا جای ممکن کوتاه نگه داریم.

## مرتبط

- [[transaction]]

## منبع

- [Django Documentation – QuerySet.select_for_update()](https://docs.djangoproject.com/en/6.0/ref/models/querysets/#select-for-update)

- [Django Documentation – Database Transactions](https://docs.djangoproject.com/en/6.0/topics/db/transactions/)

- [PostgreSQL Documentation – Explicit Locking](https://www.postgresql.org/docs/current/explicit-locking.html)
