import azure.functions as func

from outlook.connector import outlook_bp
from outlook.normalizer import outlook_normalizer_bp

from sam.connector import sam_bp
from sam.normalizer import sam_normalizer_bp
from sam.action_consumer import sam_action_bp

from notifications.notification_router import notification_router_bp
from notifications.outbox_dispatcher import outbox_dispatcher_bp


app = func.FunctionApp()

# Outlook
app.register_functions(outlook_bp)
app.register_functions(outlook_normalizer_bp)

# SAM
app.register_functions(sam_bp)
app.register_functions(sam_normalizer_bp)
app.register_functions(sam_action_bp)

# Teams notification delivery
app.register_functions(notification_router_bp)

# Notification recovery and retry
app.register_functions(outbox_dispatcher_bp)