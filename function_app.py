import azure.functions as func
from outlook.connector import outlook_bp
from outlook.normalizer import outlook_normalizer_bp
from sam.connector import sam_bp

app = func.FunctionApp()
app.register_functions(outlook_bp)
app.register_functions(outlook_normalizer_bp)
app.register_functions(sam_bp)

# Register SAM normalizer, status and notification blueprints when implemented.
