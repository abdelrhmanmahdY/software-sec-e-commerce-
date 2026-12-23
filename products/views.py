from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters, viewsets

from users.permissions import PolicyPermission, policy_required
from users.policies import PolicyAction

from .models import Category, Product
from .serializers import CategorySerializer, ProductSerializer


class CategoryViewSet(viewsets.ModelViewSet):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer
    permission_classes = [PolicyPermission]
    policy_action_map = {
        "SAFE": PolicyAction.PRODUCT_VIEW,
        "POST": PolicyAction.CATEGORY_MANAGE,
        "PUT": PolicyAction.CATEGORY_MANAGE,
        "PATCH": PolicyAction.CATEGORY_MANAGE,
        "DELETE": PolicyAction.PRODUCT_DELETE,
    }


class ProductViewSet(viewsets.ModelViewSet):
    queryset = Product.objects.all()
    serializer_class = ProductSerializer
    filter_backends = [
        DjangoFilterBackend,
        filters.OrderingFilter,
        filters.SearchFilter,
    ]
    filterset_fields = ["category", "price"]
    ordering_fields = ["price", "stock"]
    search_fields = ["name", "description"]
    permission_classes = [PolicyPermission]
    policy_action_map = {
        "SAFE": PolicyAction.PRODUCT_VIEW,
        "POST": PolicyAction.PRODUCT_MANAGE,
        "PUT": PolicyAction.PRODUCT_MANAGE,
        "PATCH": PolicyAction.PRODUCT_MANAGE,
        "DELETE": PolicyAction.PRODUCT_DELETE,
    }


@login_required
@policy_required(PolicyAction.CATEGORY_MANAGE)
def ajax_add_category(request):
    if request.method == "POST":
        name = request.POST.get("name")
        if name:
            category, _ = Category.objects.get_or_create(name=name)
            return JsonResponse({"id": category.id, "name": category.name})
    return JsonResponse({"error": "Invalid request"}, status=400)
