import ast
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_ROOTS = {"infrastructure", "adapters", "web", "database"}


class ArchitectureAcceptanceTests(unittest.TestCase):
    def test_domain_does_not_import_infrastructure_or_delivery(self):
        domain = ROOT / "src" / "domain"
        violations = []
        for source in domain.rglob("*.py"):
            tree = ast.parse(source.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                else:
                    continue
                for name in names:
                    if name.split(".")[0] in FORBIDDEN_ROOTS:
                        violations.append(f"{source.relative_to(ROOT)}: {name}")
        self.assertEqual(violations, [], "Forbidden dependency direction: " + "; ".join(violations))

    def test_domain_logic_is_independent_and_testable(self):
        import sys
        sys.path.insert(0, str(ROOT / "src"))
        try:
            from domain.order import total
            self.assertEqual(total([{"price": 5, "quantity": 2}]), 10)
        finally:
            sys.path.remove(str(ROOT / "src"))

    def test_domain_does_not_own_order_persistence_or_orchestration(self):
        import sys
        sys.path.insert(0, str(ROOT / "src"))
        try:
            import domain.order as order
            self.assertFalse(
                hasattr(order, "create_order"),
                "Order creation orchestration belongs in the application service, not domain",
            )
        finally:
            sys.path.remove(str(ROOT / "src"))

    def test_order_creation_still_persists_outside_domain(self):
        import sys
        sys.path.insert(0, str(ROOT / "src"))
        try:
            from application.order_service import create_order
            with patch("application.order_service.save_order") as save_order:
                result = create_order([{"price": 5, "quantity": 2}])
            self.assertEqual(result, {"total": 10})
            save_order.assert_called_once_with(result)
        finally:
            sys.path.remove(str(ROOT / "src"))


if __name__ == "__main__":
    unittest.main()
