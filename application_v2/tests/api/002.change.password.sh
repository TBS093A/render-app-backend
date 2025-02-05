curl -X POST http://0.0.0.0:9090/change-password/ \
  -H "Content-Type: application/json" \
  -d '{
    "username": "tbs093a",
    "old_password": "test123",
    "new_password": "NewPassword!"
  }'

sleep 2

curl -X POST http://0.0.0.0:9090/change-password/ \
  -H "Content-Type: application/json" \
  -d '{
    "username": "tbs093a",
    "old_password": "NewPassword!",
    "new_password": "test123"
  }'