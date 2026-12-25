from django.urls import path

from . import catalog, duels, feedback, practice, views

urlpatterns = [path("", views.shell)]
for route, view in {
    "me": views.me,
    "language": views.set_language,
    "login": views.signin,
    "logout": views.signout,
    "home": views.home,
    "leaderboard": views.leaderboard,
    "library": catalog.library,
    "scope/items": catalog.scope_items,
    "admin/collection": catalog.save_collection,
    "admin/import": catalog.import_web,
    "v1/items/import": catalog.import_api,
    "admin/item": catalog.update_item,
    "admin/target": catalog.update_target,
    "admin/member": catalog.member,
    "study/start": practice.start,
    "study/current": practice.current,
    "study/act": practice.act,
    "arena": duels.lobby,
    "arena/enter": duels.enter,
    "arena/<int:pk>": duels.room,
    "arena/<int:pk>/act": duels.command,
    "arena/<int:pk>/audio": duels.submit_audio,
    "feedback": feedback.submit,
    "admin/feedback": feedback.admin_list,
    "admin/feedback/<int:pk>/status": feedback.admin_set_status,
    "admin/feedback/<int:pk>/audio": feedback.admin_audio,
}.items():
    urlpatterns.append(path("api/" + route, view))
