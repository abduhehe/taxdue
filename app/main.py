    @app.post("/deadlines/{deadline_id}/reopen", response_class=HTMLResponse)
    async def reopen_deadline_route(request: Request, deadline_id: int):
        if not is_authenticated(request, settings):
            return _redirect_login(request)
        
        filters = _read_filters(request)
        item = services.reopen_deadline(settings.database_path, deadline_id, _today(settings))
        if not item:
            raise HTTPException(status_code=404, detail="Deadline not found.")
        
        return render_state_response(
            request,
            filters,
            toast={
                "kind": "success",
                "message": f"Reopened {item['client_name']} ({item['task_type']}).",
            },
        )
