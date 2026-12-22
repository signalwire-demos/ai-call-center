from app import create_app, socketio

# The server: the one load that starts the background tasks (create_app).
app = create_app(boot_tasks=True)

if __name__ == "__main__":
    socketio.run(app)
