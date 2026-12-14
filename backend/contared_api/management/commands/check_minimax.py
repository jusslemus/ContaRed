from django.core.management.base import BaseCommand, CommandError
from contared_api.minimax import MiniMaxError, complete


class Command(BaseCommand):
    help = "Comprueba MiniMax con un mensaje ficticio, sin leer datos contables."

    def handle(self, *args, **options):
        try:
            complete([{"role": "user", "content": "Prueba técnica sin datos reales. Respondé solo OK."}])
        except MiniMaxError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(self.style.SUCCESS("Conexión con MiniMax verificada. No se enviaron datos contables."))
