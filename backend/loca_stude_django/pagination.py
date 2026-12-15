from rest_framework.pagination import PageNumberPagination


class StandardPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 200


class PageNumPagination(StandardPagination):
    """与 filter `page`（UiPage FK）并存时，分页改用 page_num，避免 ?page=<页面id> 被当成页码 404。"""

    page_query_param = "page_num"
