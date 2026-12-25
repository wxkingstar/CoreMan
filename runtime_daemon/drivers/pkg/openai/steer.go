package openai

import (
	"encoding/json"
	"net/http"
)

// ReadSteer reads a POST /steer body: a message for the running turn of a
// session, as plain text or, with images and files, as content parts. It
// answers a bad request itself.
func ReadSteer(w http.ResponseWriter, r *http.Request) (sessionID, steerID string, msg ChatMessage, ok bool) {
	if r.Method != http.MethodPost {
		WriteError(w, http.StatusMethodNotAllowed, "method_not_allowed", "Only POST is accepted")
		return
	}
	var body struct {
		SessionID string          `json:"session_id"`
		SteerID   string          `json:"steer_id"`
		Text      string          `json:"text"`
		Content   json.RawMessage `json:"content"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.SessionID == "" || body.SteerID == "" || (body.Text == "" && len(body.Content) == 0) {
		WriteError(w, http.StatusBadRequest, "invalid_request_error", "session_id, steer_id and text or content are required")
		return
	}
	msg = *NewChatMessage("user", body.Text)
	if len(body.Content) > 0 {
		msg.Content = body.Content
	}
	return body.SessionID, body.SteerID, msg, true
}
