import re
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from PIL import Image, UnidentifiedImageError

from .models import Category, Item, Review

RATINGS = ["Excellent", "Good", "Fair", "Poor"]
login_req = login_required(login_url="login")
MAX_IMAGE_MB = 5
IMAGE_FORMATS = {"JPEG", "PNG", "GIF", "WEBP"}


def _cats(text):
    """'Books, gaming' -> ['books', 'gaming'] (single lowercase words only)."""
    return sorted(set(re.findall(r"[a-z]+", (text or "").lower())))


def _db_reason(exc):
    """Pull the readable message out of a trigger/constraint error."""
    return str(exc.args[-1]) if exc.args else "The database rejected the request."


def _price(text):
    try:
        p = Decimal((text or "").strip()).quantize(Decimal("0.01"))
        return p if 0 <= p < 10**8 else None
    except (InvalidOperation, ValueError):
        return None


def _image(upload):
    """Validate an uploaded photo. Returns (file_or_None, error_or_None)."""
    if not upload:
        return None, None
    if upload.size > MAX_IMAGE_MB * 1024 * 1024:
        return None, f"Image must be {MAX_IMAGE_MB} MB or smaller."
    try:
        with Image.open(upload) as img:
            fmt = img.format
            img.verify()  # catches truncated / fake image files
    except (UnidentifiedImageError, OSError, SyntaxError):
        return None, "That file is not a valid image."
    if fmt not in IMAGE_FORMATS:
        return None, "Image must be a JPEG, PNG, GIF, or WEBP file."
    upload.seek(0)
    return upload, None


# ---------------------------------------------------------------- shop / items
@login_req
def shop(request):
    q = request.GET.get("q", "").strip()                   
    cat = request.GET.get("category", "").strip().lower()      
    items = (
        Item.objects.select_related("seller")
        .prefetch_related("categories")
        .order_by("-date_posted", "-id")
    )
    if q:
        match = Q()
        for w in q.split():
            match &= Q(title__icontains=w) | Q(categories__name__icontains=w.lower())
        items = items.filter(match).distinct()
    if cat:
        items = items.filter(categories__name=cat).distinct()
    return render(request, "shop.html", {"items": items, "q": q, "cat": cat})

@login_req
def item_add(request):
    f = request.POST
    if request.method == "POST":
        title = f.get("title", "").strip()
        desc = f.get("description", "").strip()
        price = _price(f.get("price"))
        cats = _cats(f.get("categories"))
        image, image_err = _image(request.FILES.get("image"))
        today = timezone.localdate()
        if image_err:
            messages.error(request, image_err)
        elif not title:
            messages.error(request, "Title is required.")
        elif not desc:
            messages.error(request, "Description is required.")
        elif price is None:
            messages.error(request, "Price must be a number from 0.00 to 99,999,999.99.")
        elif not cats:
            messages.error(request, "At least one category is required (lowercase letters only).")
        elif Item.objects.filter(seller=request.user, date_posted=today).count() >= 2:
            messages.error(request, "Daily limit reached: you may post at most 2 items per calendar day.")
        else:
            try:
                with transaction.atomic():
                    item = Item.objects.create(
                        title=title, description=desc, price=price,
                        seller=request.user, date_posted=today, image=image,
                    )
                    item.categories.set(
                        [Category.objects.get_or_create(name=n)[0] for n in cats]
                    )
                messages.success(request, "Item posted!")
                return redirect("item_detail", pk=item.pk)
            except DatabaseError as e:
                messages.error(request, f"Database rule violated: {_db_reason(e)}.")
    my_items = (
        Item.objects.filter(seller=request.user)
        .prefetch_related("categories")
        .order_by("-date_posted", "-id")
    )
    posted_today = my_items.filter(date_posted=timezone.localdate()).count()
    return render(request, "shop/sell.html", {
        "f": f, "my_items": my_items, "posted_today": posted_today,
    })


@login_req
def item_detail(request, pk):
    item = get_object_or_404(
        Item.objects.select_related("seller").prefetch_related("categories"), pk=pk
    )
    reviews = item.reviews.select_related("reviewer").order_by("-review_date", "-id")
    mine = item.seller_id == request.user.id
    can_review = not mine and not reviews.filter(reviewer=request.user).exists()
    return render(request, "shop/item_detail.html", {
        "item": item, "reviews": reviews, "mine": mine,
        "can_review": can_review, "ratings": RATINGS,
    })


def _own_item(request, pk):
    return get_object_or_404(Item, pk=pk, seller=request.user)  # 404 if not yours


@login_req
@require_POST
def item_price(request, pk):
    item = _own_item(request, pk)
    price = _price(request.POST.get("price"))
    if price is None:
        messages.error(request, "Price must be a number from 0.00 to 99,999,999.99.")
    else:
        item.price = price
        item.save(update_fields=["price"])
        messages.success(request, "Price updated.")
    if request.POST.get("next") == "sell":
        return redirect("item_add")
    return redirect("item_detail", pk=pk)


@login_req
@require_POST
def item_image(request, pk):
    """Owner replaces (action=replace, file in 'image') or removes (action=remove) the photo."""
    item = _own_item(request, pk)
    if request.POST.get("action") == "remove":
        if item.image:
            item.image.delete(save=False)
            item.image = None
            item.save(update_fields=["image"])
            messages.success(request, "Photo removed.")
    else:
        image, err = _image(request.FILES.get("image"))
        if err:
            messages.error(request, err)
        elif image is None:
            messages.error(request, "Choose an image file to upload.")
        else:
            if item.image:
                item.image.delete(save=False)  # don't leave the old file behind
            item.image = image
            item.save(update_fields=["image"])
            messages.success(request, "Photo updated.")
    if request.POST.get("next") == "sell":
        return redirect("item_add")
    return redirect("item_detail", pk=pk)


@login_req
@require_POST
def item_delete(request, pk):
    _own_item(request, pk).delete()
    messages.success(request, "Item deleted.")
    if request.POST.get("next") == "sell":
        return redirect("item_add")
    return redirect("shop")


@login_req
@require_POST
def item_categories(request, pk):
    item = _own_item(request, pk)
    names = _cats(request.POST.get("categories"))
    if request.POST.get("action") == "add":
        item.categories.add(*[Category.objects.get_or_create(name=n)[0] for n in names])
    else:
        remaining = item.categories.exclude(name__in=names).count()
        if remaining == 0:
            messages.error(request, "Cannot remove the last category: an item must belong to at least one.")
        else:
            item.categories.remove(*item.categories.filter(name__in=names))
    return redirect("item_detail", pk=pk)


# --------------------------------------------------------------------- reviews
@login_req
@require_POST
def review_add(request, pk):
    item = get_object_or_404(Item, pk=pk)
    rating = request.POST.get("rating")
    comment = request.POST.get("comment", "").strip()[:200]
    today = timezone.localdate()
    if item.seller_id == request.user.id:
        messages.error(request, "Rule violated: you cannot review your own item.")
    elif rating not in RATINGS:
        messages.error(request, "Rating must be Excellent, Good, Fair, or Poor.")
    elif not comment:
        messages.error(request, "A comment is required.")
    elif Review.objects.filter(item=item, reviewer=request.user).exists():
        messages.error(request, "Rule violated: you have already reviewed this item (one review per item).")
    elif Review.objects.filter(reviewer=request.user, review_date=today).count() >= 2:
        messages.error(request, "Daily limit reached: you may submit at most 2 reviews per calendar day.")
    else:
        try:
            with transaction.atomic():
                Review.objects.create(item=item, reviewer=request.user,
                                      rating=rating, comment=comment, review_date=today)
            messages.success(request, "Review submitted.")
        except DatabaseError as e:
            messages.error(request, f"Database rule violated: {_db_reason(e)}.")
    return redirect("item_detail", pk=pk)


# ------------------------------------------------------------- Part 6 queries
def _queries():
    U = get_user_model()._meta.db_table  # e.g. base_baseuser
    return {
        "1": ("Most expensive item(s) in each category", [], f"""
            SELECT c.name AS category, i.id, i.title, i.price
            FROM base_item i
            JOIN base_item_categories ic ON ic.item_id = i.id
            JOIN base_category c ON c.id = ic.category_id
            WHERE i.price = (SELECT MAX(i2.price) FROM base_item i2
                             JOIN base_item_categories ic2 ON ic2.item_id = i2.id
                             WHERE ic2.category_id = c.id)
            ORDER BY c.name, i.id"""),
        "2": ("Users who posted a category X item and a category Y item on the same day",
              ["x", "y"], f"""
            SELECT DISTINCT u.username, i1.date_posted
            FROM base_item i1
            JOIN base_item_categories a ON a.item_id = i1.id
            JOIN base_category ca ON ca.id = a.category_id AND ca.name = %s
            JOIN base_item i2 ON i2.seller_id = i1.seller_id
                             AND i2.date_posted = i1.date_posted AND i2.id <> i1.id
            JOIN base_item_categories b ON b.item_id = i2.id
            JOIN base_category cb ON cb.id = b.category_id AND cb.name = %s
            JOIN {U} u ON u.id = i1.seller_id
            ORDER BY u.username"""),
        "3": ("Items by a user where every review is Excellent/Good (and 1+ review)",
              ["username"], f"""
            SELECT i.id, i.title, i.price
            FROM base_item i JOIN {U} u ON u.id = i.seller_id
            WHERE u.username = %s
              AND EXISTS (SELECT 1 FROM base_review r WHERE r.item_id = i.id)
              AND NOT EXISTS (SELECT 1 FROM base_review r WHERE r.item_id = i.id
                              AND r.rating NOT IN ('Excellent', 'Good'))"""),
        "4": ("User(s) who posted the most items on a date (YYYY-MM-DD)", ["date"], f"""
            SELECT u.username, COUNT(*) AS items_posted
            FROM base_item i JOIN {U} u ON u.id = i.seller_id
            WHERE i.date_posted = %s
            GROUP BY u.id, u.username
            HAVING COUNT(*) = (SELECT MAX(n) FROM (SELECT COUNT(*) AS n FROM base_item
                                                   WHERE date_posted = %s
                                                   GROUP BY seller_id) t)"""),
        "5": ("Users whose reviews are ALL Poor", [], f"""
            SELECT u.username, COUNT(*) AS reviews_written
            FROM base_review r JOIN {U} u ON u.id = r.reviewer_id
            GROUP BY u.id, u.username
            HAVING COUNT(*) = SUM(CASE WHEN r.rating = 'Poor' THEN 1 ELSE 0 END)"""),
        "6": ("Users whose items have never received a Poor review", [], f"""
            SELECT u.username
            FROM {U} u
            WHERE EXISTS (SELECT 1 FROM base_item i WHERE i.seller_id = u.id)
              AND NOT EXISTS (SELECT 1 FROM base_item i
                              JOIN base_review r ON r.item_id = i.id
                              WHERE i.seller_id = u.id AND r.rating = 'Poor')"""),
    }


@login_req
def queries(request):
    qs = _queries()
    n = request.GET.get("q")
    result = None
    if n in qs:
        title, fields, sql = qs[n]
        params = [request.GET.get(k, "").strip().lower() if k in ("x", "y")
                  else request.GET.get(k, "").strip() for k in fields]
        if n == "4":
            params = params * 2  # date is used twice in the SQL
        if all(params):
            with connection.cursor() as cur:
                cur.execute(sql, params)
                result = {"title": title, "cols": [c[0] for c in cur.description],
                          "rows": cur.fetchall()}
        else:
            messages.error(request, "Missing input: fill in every field for that query before running it.")
    return render(request, "shop/queries.html", {"result": result, "qs": qs})