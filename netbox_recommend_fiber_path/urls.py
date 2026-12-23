from django.urls import path
from . import views

app_name = 'netbox_recommend_fiber_path'

urlpatterns = [
    path('', views.HomeView.as_view(), name='home'),
    path('recommend/', views.RecommendFiberPathView.as_view(), name='recommend_fiber_path'),
    path('save_path/', views.SaveFiberPathView.as_view(), name='save_fiber_path'),
    path('calculate/', views.CalculatePathView.as_view(), name='calculate_path'),
    path('api/get_fiber_type/', views.GetFiberTypeView.as_view(), name='get_fiber_type'),
    path('view_svg/<str:request_id>/', views.ViewSavedSVGView.as_view(), name='view_saved_svg'),
    path('settings/', views.SettingsView.as_view(), name='settings'),
    path('docs/', views.DocumentationView.as_view(), name='documentation'),
]
