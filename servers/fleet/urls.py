from django.urls import path

from . import views

urlpatterns = [
    path('shift/', views.my_shift),
    path('shift/check-out/', views.check_out),
    path('shift/check-in/', views.check_in),
    path('photos/<int:photo_id>/file/', views.photo_file),
    path('admin/owners/', views.owners),
    path('admin/vehicles/', views.vehicles),
    path('admin/vehicles/<int:vehicle_id>/approval/', views.vehicle_approval),
    path('admin/engagements/', views.engagements),
    path('admin/engagements/<int:engagement_id>/terms/', views.engagement_terms),
    path('admin/engagements/<int:engagement_id>/end/', views.engagement_end),
    path('admin/shifts/', views.shifts),
    path('admin/shifts/<int:shift_id>/', views.shift_detail),
    path('admin/drivers/', views.drivers),
    path('admin/shifts/<int:shift_id>/close/', views.shift_close),
    path('admin/shifts/<int:shift_id>/cash/', views.shift_cash),
    path('admin/shortfalls/', views.shortfalls),
    path('admin/shortfalls/<int:shortfall_id>/decide/', views.shortfall_decide),
    path('admin/markets/<str:country>/fleet-toggle/', views.fleet_toggle),
]
