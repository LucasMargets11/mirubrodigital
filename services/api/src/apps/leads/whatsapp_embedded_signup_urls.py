"""PROD-14: rutas de Embedded Signup del comercio (ver whatsapp_embedded_signup_views)."""
from django.urls import path

from .whatsapp_embedded_signup_views import (
    EmbeddedSignupAttemptsView, EmbeddedSignupAttemptView, EmbeddedSignupCancelView, EmbeddedSignupCompleteView,
    EmbeddedSignupDisconnectView,
    EmbeddedSignupReadinessView, EmbeddedSignupResumeView,
)

urlpatterns = [
    path('', EmbeddedSignupReadinessView.as_view(), name='whatsapp-embedded-signup'),
    path('attempts/', EmbeddedSignupAttemptsView.as_view(), name='whatsapp-embedded-signup-attempts'),
    path('attempts/<str:attempt_id>/', EmbeddedSignupAttemptView.as_view(), name='whatsapp-embedded-signup-attempt'),
    path('attempts/<str:attempt_id>/complete/', EmbeddedSignupCompleteView.as_view(),
         name='whatsapp-embedded-signup-complete'),
    path('attempts/<str:attempt_id>/cancel/', EmbeddedSignupCancelView.as_view(),
         name='whatsapp-embedded-signup-cancel'),
    path('attempts/<str:attempt_id>/resume/', EmbeddedSignupResumeView.as_view(),
         name='whatsapp-embedded-signup-resume'),
    path('channels/<str:channel_id>/disconnect/', EmbeddedSignupDisconnectView.as_view(),
         name='whatsapp-embedded-signup-disconnect'),
]
