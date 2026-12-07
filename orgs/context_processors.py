def state(request):
    current_state = getattr(request, "state", None)

    is_state_admin = False
    if request.user.is_authenticated and current_state:
        is_state_admin = (
            request.user.profile.state_admin_roles
            .filter(state=current_state)
            .exists()
        )
    return {
        "current_state": current_state,
        "is_state_admin": is_state_admin,
    }